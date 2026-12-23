"""The sandbox around every command that the model can influence (run_shell, probes, the check, guards).
Linux uses bubblewrap. macOS uses Seatbelt (sandbox-exec). Both are built from the same profile data.

The sandbox uses an allowlist, not a denylist. Without it, model commands could read credentials,
write the settings of the user and the queue, use the network and the local API, and start host programs.
Profiles are data (config.SANDBOX_STRICT). The config FILE defines looser profiles and assigns them per repo.
  strict (default): read-only filesystem. An empty $HOME with only toolchains bound back read-only. The worktree is writable.
                    The live repo is read-only except its report files. Host mounts and runtime directories are hidden.
                    Clean environment. No network. Own PID namespace.
A looser profile can add network, drop the PID namespace, un-hide or expose paths and keep extra env names. The sandbox does NOT
contain code that a profile lets reach the host. One example is a host-program bridge that stays reachable through an exposed runtime socket.

    python3 -m gatehouse.sandbox --repo R --wt W [--profile P] -- <command>     # run one command as a check runs it
"""
import argparse, glob as _glob, os, subprocess, sys


def profile(cfg, repo, name=None):
    repos = {os.path.realpath(os.path.expanduser(k)): v for k, v in cfg.sandbox["repos"].items()}
    name = name or repos.get(os.path.realpath(str(repo)), cfg.sandbox["default"])
    return name, cfg.sandbox["profiles"].get(name, cfg.sandbox["profiles"]["strict"])


def backend(cfg):
    """The sandbox program: bubblewrap on Linux, Seatbelt (sandbox-exec) on macOS. The config FILE can name one."""
    b = cfg.sandbox.get("backend", "auto")
    if b == "auto":
        return "seatbelt" if sys.platform == "darwin" else "bwrap"
    return b


def build(cmd, cfg, repo, wt, profile_name=None):
    """bash command -> argv that runs it in the sandbox of the repo."""
    _, P = profile(cfg, repo, profile_name)
    if backend(cfg) == "seatbelt":
        return _seatbelt_argv(cmd, cfg, repo, wt, P)
    return _bwrap_argv(cmd, cfg, repo, wt, P)


def _private_dirs(cfg, home):
    """Gatehouse state that commands must not read: the home of Gatehouse (api_token, logs, hints) and the queue. Inside
    $HOME they are hidden with it. Outside $HOME they are hidden on their own."""
    out = []
    for d in (cfg.home, cfg.queue_dir):
        d = os.path.realpath(os.path.expanduser(str(d)))
        if os.path.isdir(d) and not (d + "/").startswith(os.path.realpath(home) + "/") and d not in out:
            out.append(d)
    return out


def _env(cfg, P, home, tmp):
    """The clean environment of a sandboxed command: a fixed allowlist, nothing inherited by default."""
    # PYTHONDONTWRITEBYTECODE: without it, a same-size edit in the same second as the baseline check imports a stale .pyc
    # npm_config_cache: ~/.npm is read-only. A writable cache lets a run plant packages for npm of the user
    env = {"HOME": home, "PYTHONDONTWRITEBYTECODE": "1", "npm_config_cache": f"{tmp}/.npm"}
    keep = list(cfg.sandbox["env"]) + [k for k in cfg.job_env_allow if not k.startswith("GATEHOUSE_")] + list(P.get("env", []))
    reserved = getattr(cfg, "model_key_envs", [getattr(cfg, "api_key_env", "")])
    env.update({k: os.environ[k] for k in keep if k in os.environ and k not in reserved})
    if "GATEHOUSE_RUN_ID" in os.environ:
        env["GATEHOUSE_RUN_ID"] = os.environ["GATEHOUSE_RUN_ID"]  # identify this run's remaining children on cancellation
    return env


def _reports(cfg, repo):
    """Only grant write access to existing regular reports within the live checkout."""
    root = os.path.realpath(repo)
    for pattern in cfg.writable_globs:
        if os.path.isabs(pattern) or ".." in pattern.split("/"):
            continue
        count = 0
        for rel in _glob.iglob(pattern, root_dir=root, recursive=True):
            path = os.path.normpath(os.path.join(root, rel))
            if (".git" in rel.split("/") or os.path.realpath(path) != path
                    or os.path.commonpath([root, path]) != root or not os.path.isfile(path)):
                continue
            yield path
            count += 1
            if count >= 400:
                break


def _bwrap_argv(cmd, cfg, repo, wt, P):
    bwrap = cfg.bwrap
    if not os.path.exists(bwrap):
        raise SystemExit("bwrap missing: refusing to run model commands without the sandbox")
    home = os.path.expanduser("~"); ro = str(repo)
    argv = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    for pattern in P.get("devices", []):                     # GPU device nodes, if present
        for d in sorted(_glob.glob(pattern)):
            argv += ["--dev-bind", d, d]
    for d in P.get("hide", []):                              # host mounts and runtime sockets: empty
        if os.path.isdir(d):
            argv += ["--tmpfs", d]
    for d in P.get("expose", []):                            # bound back from under a hidden directory
        if os.path.exists(d):
            argv += ["--bind", d, d]
    argv += ["--tmpfs", home]                                # none of $HOME, except what is bound back below
    for d in _private_dirs(cfg, home):
        argv += ["--tmpfs", d]
    for rel in cfg.sandbox["home_ro"]:
        src = os.path.join(home, rel)
        if os.path.exists(src):
            argv += ["--ro-bind", src, src]
    for rel in P.get("home_rw", []):
        src = os.path.join(home, rel)
        os.makedirs(src, exist_ok=True)
        argv += ["--bind", src, src]
    for src in P.get("ro", []):
        if os.path.exists(src):
            argv += ["--ro-bind", src, src]
    argv += ["--ro-bind", ro, ro]
    for f in _reports(cfg, ro):
        argv += ["--bind", f, f]
    for src in P.get("rw", []):
        if os.path.exists(src):
            argv += ["--bind", src, src]
    argv += ["--bind", str(wt), str(wt)]
    gitfile = os.path.join(str(wt), ".git")
    if os.path.lexists(gitfile):   # read-only: a rewritten .git would point the worker's own git at a git dir the model made
        argv += ["--ro-bind", gitfile, gitfile]
    argv += ["--unshare-user", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try"]
    if P.get("pid", True):
        argv += ["--unshare-pid"]
    if not P.get("network"):
        argv += ["--unshare-net"]
    argv += ["--clearenv"]
    for k, v in _env(cfg, P, home, "/tmp").items():
        argv += ["--setenv", k, v]
    argv += ["--die-with-parent", "--new-session", "bash", "-c", cmd]
    return argv


SANDBOX_EXEC = "/usr/bin/sandbox-exec"
# mach services that ordinary command-line tools need: user and group lookup, logging, preferences. Not LaunchServices:
# it opens apps outside the sandbox, so it stays denied (the macOS form of a host-program bridge).
_MACH_BASE = ["com.apple.system.opendirectoryd.libinfo", "com.apple.system.opendirectoryd.membership",
              "com.apple.system.notification_center", "com.apple.logd", "com.apple.system.logger", "com.apple.diagnosticd",
              "com.apple.SecurityServer"]
_MACH_NET = ["com.apple.dnssd.service", "com.apple.mDNSResponder", "com.apple.trustd", "com.apple.trustd.agent",
             "com.apple.SystemConfiguration.configd", "com.apple.networkd"]


def _mac_temp_dirs():
    """macOS has no private /tmp for the command: hide the shared /tmp and the per-user temp root of the user (other apps keep
    files there). The command gets its own TMPDIR inside the Gatehouse home."""
    if sys.platform != "darwin":
        return []
    out = ["/private/tmp"]
    t = os.environ.get("TMPDIR", "")
    if t.startswith(("/var/folders/", "/private/var/folders/")):
        out.append(os.path.dirname(os.path.realpath(t).rstrip("/")))   # .../folders/xx/yyyy (holds T/, C/ and 0/)
    return out


def _q(path):
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _forms(path):
    """A path as given and with symlinks resolved (/tmp is /private/tmp on macOS). Seatbelt matches real paths."""
    p = os.path.abspath(os.path.expanduser(str(path)))
    return list(dict.fromkeys([p, os.path.realpath(p)]))


def _subpaths(paths):
    return " ".join(f"(subpath {_q(f)})" for p in paths for f in _forms(p))


def _ancestors(paths, hidden):
    """The parent folders between each hidden folder and each allowed path inside it, in both path forms."""
    out = []
    for p in paths:
        for f in _forms(p):
            for h in (x for hp in hidden for x in _forms(hp)):
                if not f.startswith(h.rstrip("/") + "/"):
                    continue
                d = os.path.dirname(f)
                while len(d) >= len(h):
                    if d not in out:
                        out.append(d)
                    d = os.path.dirname(d)
    return out


def seatbelt_profile(cfg, repo, wt, P, tmp, home=None):
    """The Seatbelt (SBPL) profile for one command. Deny by default. The LAST matching rule wins, so each allow that
    opens a path inside a hidden folder comes after the deny of that folder."""
    home = home or os.path.expanduser("~")
    ro = [os.path.join(home, rel) for rel in cfg.sandbox["home_ro"]] + list(P.get("ro", [])) + [str(repo)]
    rw = ([str(wt), tmp] + [os.path.join(home, rel) for rel in P.get("home_rw", [])] + list(P.get("rw", []))
          + list(P.get("expose", []))
          + list(_reports(cfg, repo)))
    hide = [home] + _private_dirs(cfg, home) + [d for d in P.get("hide", []) if os.path.isdir(d)] + _mac_temp_dirs()
    lines = [
        "(version 1)",
        "(deny default)",
        "(allow process-exec process-fork)",
        "(allow file-map-executable)",                        # dyld maps libraries: without it nothing starts
        "(allow sysctl-read)",
        "(allow ipc-posix-sem ipc-posix-shm)",
        "(allow pseudo-tty)",
        "(allow file-read*)",
        f"(deny file-read* {_subpaths(hide)})",
    ]
    anc = _ancestors(ro + rw, hide)
    if anc:   # a path inside a hidden folder is reachable only if its parent folders can be looked up (metadata only)
        lines.append(f"(allow file-read-metadata {' '.join(f'(literal {_q(d)})' for d in anc)})")
    lines += [
        f"(allow file-read* {_subpaths(ro + rw)})",
        f"(allow file-write* {_subpaths(rw)})",
        f"(deny file-write* (literal {_q(os.path.join(str(wt), '.git'))}) (literal {_q(os.path.join(os.path.realpath(str(wt)), '.git'))}))",
        '(allow file-write* file-read* file-ioctl (literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty")'
        ' (literal "/dev/stdout") (literal "/dev/stderr") (regex #"^/dev/fd/[0-9]+$")'
        ' (literal "/dev/dtracehelper") (regex #"^/dev/ttys[0-9]+$") (literal "/dev/ptmx"))',
        f"(allow mach-lookup (global-name {' '.join(_q(n) for n in _MACH_BASE)}))",
    ]
    if P.get("pid", True):                                    # only own processes: no signals to or details of others
        lines += ["(allow signal (target same-sandbox))", "(allow process-info* (target same-sandbox))"]
    else:
        lines += ["(allow signal)", "(allow process-info*)"]
    if P.get("network"):
        lines += ["(allow network* system-socket)", f"(allow mach-lookup (global-name {' '.join(_q(n) for n in _MACH_NET)}))"]
    lines += list(P.get("seatbelt", []))                      # extra SBPL lines from the config FILE (for example GPU access)
    return "\n".join(lines) + "\n"


def _seatbelt_argv(cmd, cfg, repo, wt, P):
    if not os.path.exists(SANDBOX_EXEC):
        raise SystemExit("sandbox-exec missing: refusing to run model commands without the sandbox")
    home = os.path.expanduser("~")
    # macOS cannot give the command a private /tmp, so it gets its own writable folder and TMPDIR points there
    tmp = os.path.join(str(cfg.home), "tmp", os.path.basename(str(wt)))
    os.makedirs(tmp, exist_ok=True)
    for rel in P.get("home_rw", []):                          # as with bubblewrap: the writable cache folders exist
        os.makedirs(os.path.join(home, rel), exist_ok=True)
    env = _env(cfg, P, home, tmp)
    env.update(TMPDIR=tmp + "/", XDG_CACHE_HOME=f"{tmp}/.cache")
    profile_text = seatbelt_profile(cfg, repo, wt, P, tmp, home)
    return (["/usr/bin/env", "-i"] + [f"{k}={v}" for k, v in env.items()]
            + [SANDBOX_EXEC, "-p", profile_text, "/bin/bash", "-c", cmd])


def main(argv=None):
    from gatehouse.config import load
    ap = argparse.ArgumentParser(); ap.add_argument("--repo", required=True); ap.add_argument("--wt", required=True)
    ap.add_argument("--profile"); ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    cmd = " ".join(a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd)
    cfg = load()
    return subprocess.run(build(cmd, cfg, os.path.realpath(a.repo), os.path.realpath(a.wt), a.profile), cwd=a.wt).returncode


if __name__ == "__main__":
    sys.exit(main())
