"""One place for every path, port, name and project-specific behavior. Precedence: env, then config file, then default.

Defaults are neutral (home ~/.gatehouse, nothing project-specific is on). Put what a project needs in <home>/config.toml (or
GATEHOUSE_CONFIG). That includes its model server, custom tools (such as a headless renderer), lead-owned check folders,
report files that the checks write into the live repo, health patterns, an engine stats adapter and sandbox profiles.
See docs/CONFIG.md for every key.
"""
import os, pathlib, re, shutil, shlex, sys, tomllib


def _expand(p):
    return os.path.expanduser(p) if isinstance(p, str) else p


class Config:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def as_dict(self):
        d = {}
        for k, v in self.__dict__.items():
            if isinstance(v, pathlib.Path):
                d[k] = str(v)
            elif isinstance(v, list):
                d[k] = list(v)
            else:
                d[k] = v
        return d

    def __repr__(self):
        return f"Config({self.__dict__!r})"


# Environment keys that a job spec can set (delegate refuses other keys and the dispatcher drops them). They reach the worker
# process, which is not in the sandbox. GATEHOUSE_MODEL picks a [models.NAME] profile of the config file.
JOB_ENV_ALLOW = ["GATEHOUSE_MODEL"]
# Keys that no job can set, whatever job_env_allow says: they change how the worker, git or the interpreters run
# (code injection) or which settings Gatehouse uses. GATEHOUSE_URL is allowed only if the config file lists it.
JOB_ENV_DENY = re.compile(r"^(LD_|DYLD_|PYTHON|GIT_|NODE_|NPM_CONFIG_|PERL5|RUBY|BASH_ENV$|ENV$|PATH$|HOME$|SHELL$|IFS$|TMPDIR$"
                          r"|GATEHOUSE_(?!MODEL$|URL$))", re.I)


def job_env_ok(key):
    return isinstance(key, str) and bool(key) and not JOB_ENV_DENY.match(key)


def ensure_home(path):
    """Create the Gatehouse home with mode 0700. It holds the API token, model transcripts and repo code. An existing home
    that other users can read is tightened to 0700."""
    p = pathlib.Path(path)
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if p.stat().st_mode & 0o077:
            p.chmod(0o700)
    except OSError:
        pass
    return p

# Sandbox for every command that the model can influence (run_shell, probes, the check, guards). Profiles are data. The only
# built-in profile is strict: read-only filesystem, an empty $HOME with toolchains bound back read-only, worktree writable, live
# repo read-only, host mount and runtime directories hidden (`hide`), clean environment, no network, own PID namespace.
# A deployment defines looser profiles in its config file and assigns them per repo ([sandbox.repos] "<repo path>" = "<profile>").
# Profile keys:
#   network, pid (bool) | hide (host paths replaced by an empty tmpfs) | expose (paths under a hidden one, bound back read-write)
#   env (extra env names to keep) | home_rw, rw, ro (writable $HOME-relative paths / writable absolute paths / read-only absolute paths)
#   devices (device-node globs bound in if present: GPUs for headless browsers and 3D tools)
SANDBOX_HOME_RO = [".asdf", ".tool-versions", ".nvm", ".pyenv", ".cache/ms-playwright", ".cache/pip", ".npm", ".bun/bin", ".cargo/bin",
                   ".rustup", ".local/bin", ".local/lib", ".local/share/uv/python", ".local/share/uv/tools", ".local/share/mise", ".volta"]
# not ~/.gitconfig (it can hold credentials: url.insteadOf with a token, http.extraheader), not uv's credentials store

# Health rules (gatehouse.health). progress: numbers that the "flat" flag compares between check outputs. bad: failure kinds for the "bad" flag.
HEALTH = {"idle_turns": 120, "idle_edits": 5, "flat_min": 45, "flat_checks": 3, "long_min": 180,
          "progress": r": \d+(?:\.\d+)?|\b\d+\.\d+\b", "bad": r"timed out|TIMED OUT|KILLED|regress:\w+"}

# Model tuning (worker loop). The defaults are safe for an unknown model. Set them per deployment ([tuning]) or per model
# ([models.NAME.tuning]). context: the context of the model in tokens. compact_at (tokens) and history_chars default from it.
# temperature: left out of requests unless set. reasoning_effort: true = send `reasoning_effort` (+ chat_template_kwargs) from
# the --effort of the job (servers that do not know these fields can reject them). Edit pressure: after nudge_at turns without an
# edit, the model gets a nudge. From lock_explore_at the exploring tools are hidden. From lock_probe_at the probe tools are hidden too.
# Stalls: the run is flagged for the lead after stall_checks check calls without new numbers, or stall_turns turns, or stall_min
# minutes without new numbers (0 turns a rule off). After a lead note, no flag for stall_quiet_turns turns.
MODEL_TUNING = {"context": 32_768, "compact_at": None, "compact_keep": 8, "history_chars": None, "max_tokens": 4_096,
                "temperature": None, "reasoning_effort": False, "vision": False,
                "nudge_at": [8, 14, 20, 26, 32, 38, 44, 50], "lock_explore_at": 14, "lock_probe_at": 20,
                "stall_checks": 6, "stall_turns": 120, "stall_min": 20, "stall_quiet_turns": 30}


def _tuning(*layers):
    t = dict(MODEL_TUNING)
    for layer in layers:
        t.update(layer or {})
    t["compact_at"] = int(t["compact_at"] or t["context"] * 0.75)
    t["history_chars"] = int(t["history_chars"] or t["context"] * 1.5)    # code is ~2.3 chars/token: this keeps old tool output in bounds
    return t
SANDBOX_ENV = ["PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "USER", "LOGNAME", "SHELL", "ASDF_DIR", "ASDF_DATA_DIR",
               "ASDF_PYTHON_VERSION", "ASDF_NODEJS_VERSION", "PLAYWRIGHT_BROWSERS_PATH"]
SANDBOX_STRICT = {"network": False, "pid": True, "hide": ["/mnt", "/media", "/run", "/Volumes"], "expose": [], "env": [],
                  "home_rw": [], "rw": [], "ro": [], "devices": [], "seatbelt": []}
# GPU device nodes expose kernel driver code to the model: opt-in per profile, for example devices = ["/dev/dri", "/dev/nvidia*"]
SANDBOX_PROFILES = {"strict": SANDBOX_STRICT}


def _sandbox(c):
    profiles = {k: dict(v) for k, v in SANDBOX_PROFILES.items()}
    for name, over in (c.get("profiles") or {}).items():
        profiles.setdefault(name, dict(SANDBOX_STRICT)).update(over)   # a new profile starts from strict
    return {"backend": c.get("backend", "auto"), "default": c.get("default", "strict"), "home_ro": list(c.get("home_ro", SANDBOX_HOME_RO)),
            "env": list(c.get("env", SANDBOX_ENV)), "repos": dict(c.get("repos") or {}), "profiles": profiles}


def load():
    home_env = os.environ.get("GATEHOUSE_HOME")
    home = _expand(home_env) if home_env else os.path.expanduser("~/.gatehouse")

    cfg_file = os.environ.get("GATEHOUSE_CONFIG") or str(pathlib.Path(home) / "config.toml")
    file_cfg = {}
    if cfg_file and os.path.exists(cfg_file):
        with open(cfg_file, "rb") as f:
            file_cfg = tomllib.load(f)

    def pick(key, env_names, default):
        for e in (env_names if isinstance(env_names, list) else [env_names]):
            v = os.environ.get(e)
            if v is not None and v != "":
                return v
        if key in file_cfg:
            return file_cfg[key]
        return default

    def pick_int(key, env_names, default):
        v = pick(key, env_names, default)
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    def pick_list(key, default):
        v = file_cfg.get(key, default)
        if isinstance(v, str):
            v = [v]
        return list(v)

    home_path = _expand(str(home))
    bwrap_default = shutil.which("bwrap") or next((p for p in ("/usr/bin/bwrap", "/home/linuxbrew/.linuxbrew/bin/bwrap",
                                                               "/opt/homebrew/bin/bwrap") if os.path.exists(p)), "bwrap")
    worker_default = [sys.executable, "-m", "gatehouse.worker"]

    H = pathlib.Path(home_path)
    quiet_file = _expand(str(pick("quiet_file", ["GATEHOUSE_QUIET"], "")))          # optional: while this file exists, model calls wait
    queue_dir = _expand(str(pick("queue_dir", ["GATEHOUSE_QUEUE"], str(H / "queue"))))
    max_runs_file = _expand(str(pick("max_runs_file", ["GATEHOUSE_MAX_RUNS_FILE"], str(H / "MAXRUNS"))))
    board_file = _expand(str(pick("board_file", ["GATEHOUSE_BOARD"], str(H / "board.json"))))
    engine = dict(file_cfg.get("engine") or {})
    engine.setdefault("kind", ""); engine.setdefault("label", engine["kind"])
    if os.environ.get("GATEHOUSE_ENGINE_CONTAINER"):
        engine["container"] = os.environ["GATEHOUSE_ENGINE_CONTAINER"]

    model = str(pick("model", ["GATEHOUSE_MODEL"], ""))
    models = file_cfg.get("models") or {}
    prof = models.get(model, {})
    # Jobs can switch profiles. Reserve every model credential across all profiles.
    model_keys = sorted({str(p["api_key_env"]) for p in (file_cfg, *models.values()) if p.get("api_key_env")})
    return Config(
        home=home_path,
        url=str(os.environ.get("GATEHOUSE_URL") or prof.get("url") or file_cfg.get("url") or ""),   # OpenAI-compatible base URL
        model=model,                                               # model name sent to the server
        api_key_env=str(prof.get("api_key_env") or file_cfg.get("api_key_env") or ""),   # env var that holds a bearer key (hosted APIs)
        model_key_envs=model_keys,
        agent=str(pick("agent", ["GATEHOUSE_AGENT"], "gatehouse")),   # commit author, message prefix, user agent
        cleanup_worktrees=file_cfg.get("cleanup_worktrees") is True,
        cleanup_archive=pick_list("cleanup_archive", []),
        cleanup_discard_ignored=pick_list("cleanup_discard_ignored", []),
        branch_prefix=str(pick("branch_prefix", ["GATEHOUSE_BRANCH_PREFIX"], "gatehouse/")),
        default_branch=str(pick("default_branch", [], "")),     # "" = the current branch of the live repo
        quiet_file=quiet_file,
        queue_dir=queue_dir,
        max_runs_file=max_runs_file,
        max_runs=pick_int("max_runs", ["GATEHOUSE_MAX_RUNS"], 8),
        stagger_s=pick_int("stagger_s", ["GATEHOUSE_STAGGER_S"], 12),
        min_free_gb=pick_int("min_free_gb", ["GATEHOUSE_MIN_FREE_GB"], 12),
        board_file=board_file,
        search_url=str(pick("search_url", ["GATEHOUSE_SEARCH_URL"], "")),   # SearXNG base URL. "" = no web_search or web_fetch tools
        engine=engine,                                             # watch-page engine stats adapter: {kind, container, label}
        bwrap=str(pick("bwrap", [], bwrap_default)),   # config file only: an env override lets a job spec replace the sandbox
        writable_globs=pick_list("writable_globs", []),            # report files in the live repo that the checks can write (glob, repo-relative)
        lead_paths=pick_list("lead_paths", []),                    # lead-owned check folders: always from the default branch, and part of
                                                                   # the check cache key
        shell_warnings=list(file_cfg.get("shell_warnings", [])),   # [{pattern, unless, message}] added to matching run_shell output
        # folders (worktree-relative) whose NEW files a probe/shell may keep: screenshots, build output, renders. Never committed or owned.
        scratch=[str(x).strip("/") for x in pick_list("scratch", [".scratch"])],
        tools=dict(file_cfg.get("tools") or {}),                   # custom tools that a job turns on with --tool NAME (docs/CONFIG.md)
        health={**HEALTH, **(file_cfg.get("health") or {})},
        tuning=_tuning(file_cfg.get("tuning"), prof.get("tuning")),
        gpu=str(pick("gpu", [], "")),                              # watch-page GPU stats adapter (gatehouse/adapters.py). "" = none
        worker_cmd=shlex.split(os.environ["GATEHOUSE_WORKER_CMD"]) if os.environ.get("GATEHOUSE_WORKER_CMD") else list(worker_default),
        sandbox=_sandbox(file_cfg.get("sandbox", {})),
        job_env_allow=[k for k in pick_list("job_env_allow", JOB_ENV_ALLOW) if job_env_ok(k) and k not in model_keys],
    )
