#!/usr/bin/env python3
"""The lead's API over the file queue: delegate, watch, review, steer, cancel, retry worker runs."""
import argparse
import contextlib
import fcntl
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import time

import turngreen.config as config
import turngreen.osutil as osutil
import turngreen.gitsafe as gitsafe
import math

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")   # \Z: "$" also matches before a final newline
FINISHED = {"pass", "fail", "setup_error", "already_passes", "cancelled", "lost"}


class JobError(Exception):
    pass


def _cfg():
    return config.load()


def _live_head_tail(f):
    try:
        with open(f, "rb") as fh:
            first = fh.readline()
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 4096))
            tail = fh.read()
    except OSError:
        return None, None
    try:
        start = json.loads(first)
    except Exception:
        start = None
    return start, tail


def _end_event_status(tail):
    if not tail:
        return None
    # find the last line-like chunk with type end
    for line in reversed(tail.splitlines()):
        try:
            o = json.loads(line)
        except Exception:
            continue
        if o.get("type") == "end":
            return o
    # the tail can start mid-line, so scan for the end event
    try:
        text = tail.decode(errors="replace")
        # crude: find the last '"type": "end"' and parse back to the nearest opening brace
        idx = text.rfind('"type": "end"')
        if idx >= 0:
            depth = 0
            start = idx
            while start > 0:
                if text[start] == '}':
                    depth += 1
                elif text[start] == '{':
                    depth -= 1
                    if depth == 0:
                        break
                start -= 1
            o = json.loads(text[start:])
            if o.get("type") == "end":
                return o
    except Exception:
        pass
    return None


def _result_summary(cfg, name):
    f = pathlib.Path(cfg.home) / "logs" / f"{name}.result.json"
    try:
        text = f.read_text()
    except OSError:
        return None
    lines = [l for l in text.strip().splitlines() if l.strip()]
    if not lines:
        return None
    try:
        o = json.loads(lines[-1])
    except Exception:
        return None
    return o if isinstance(o, dict) and o.get("status") else None   # stderr also lands here, so only a worker summary counts


def _pid_alive(pid):
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _unknown(cfg, name):
    # name the queue: a CLI run without the deployment's TURNGREEN_HOME looks in the default home and finds nothing
    return JobError(f"unknown job: {name} (looked in {cfg.queue_dir}; another deployment? set TURNGREEN_HOME or TURNGREEN_CONFIG)")


def _is_worker(pid, name):
    """True only if the pid is a worker process for this job (its command line has `--name <name>`)."""
    argv = osutil.cmdline(pid)
    return any(argv[i] == "--name" and argv[i + 1] == name for i in range(len(argv) - 1))


def _worker_group(pid, name, run_id):
    """Dispatch starts a fresh session. Recheck its leader before each group signal."""
    try:
        return (isinstance(pid, int) and pid > 1 and os.getpgid(pid) == pid
                and _is_worker(pid, name) and osutil.matches_run(pid, run_id))
    except (OSError, OverflowError):
        return False


@contextlib.contextmanager
def job_lock(cfg, name):
    """Serialize the handoff from queued to launched with cancellation of this job."""
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise JobError("invalid job name")
    locks = config.ensure_home(cfg.home) / "locks"
    locks.mkdir(exist_ok=True)
    with (locks / name).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _launch_record(cfg, name):
    try:
        data = json.loads((pathlib.Path(cfg.home) / "logs" / f"{name}.worker.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _spec_paths(cfg):
    q = pathlib.Path(cfg.queue_dir)
    waiting = {p.stem: p for p in q.glob("*.json") if not p.name.startswith(".tmp-")}
    launched = {}
    lp = q / "launched"
    if lp.exists():
        for p in lp.glob("*.json"):
            launched[p.stem] = p
    return waiting, launched


def _cancelled_marker(cfg, name):
    return pathlib.Path(cfg.home) / "cancelled" / name


def _spec(p):
    try:
        return json.loads(p.read_text())
    except Exception:
        return {"name": p.stem, "repo": "", "args": [], "env": {}, "requires": []}


def _known_names(cfg):
    waiting, launched = _spec_paths(cfg)
    cancelled = set()
    cp = pathlib.Path(cfg.home) / "cancelled"
    if cp.exists():
        cancelled = {p.name for p in cp.iterdir() if p.is_file()}
    return waiting, launched, cancelled


def status(name, cfg=None):
    cfg = cfg or _cfg()
    waiting, launched, cancelled = _known_names(cfg)
    if name not in waiting and name not in launched and name not in cancelled:
        raise _unknown(cfg, name)

    branch = f"{cfg.branch_prefix}{name}"
    state = None
    summary = None

    marker = _cancelled_marker(cfg, name)
    live = pathlib.Path(cfg.home) / "live" / f"{name}.jsonl"
    start, tail = _live_head_tail(live)
    end = _end_event_status(tail)
    result = _result_summary(cfg, name)

    if marker.exists():
        state = "cancelled"
    elif name in waiting:
        spec = _spec(waiting[name])
        reqs = spec.get("requires", []) or []
        if any(not os.path.exists(r) for r in reqs):
            state = "waiting"
        else:
            state = "queued"
    else:
        # launched
        pid = start.get("pid") if isinstance(start, dict) else None
        if end is not None:
            summary = end
            state = end.get("status") or "fail"
        elif isinstance(pid, int) and _pid_alive(pid):
            state = "running"
        elif result is not None:
            summary = result
            state = result.get("status") or "fail"
        else:
            # no end event and no result summary
            if isinstance(start, dict):
                pid = start.get("pid")
                try:
                    pid = int(pid)
                except Exception:
                    pid = None
                if pid is not None and _pid_alive(pid):
                    state = "running"
                else:
                    state = "lost"
            else:
                # A launcher can exit before the first event (for instance a
                # missing module). Older dispatchers leave no launch record.
                pid = _launch_record(cfg, name).get("pid")
                state = "lost" if pid and not _is_worker(pid, name) else "starting"

    if state in FINISHED or state == "running" or state == "starting":
        pass
    # waiting or queued jobs have no summary
    if state in ("waiting", "queued", "starting"):
        summary = summary if end is not None else None
        if result is not None and state == "starting":
            summary = result
    if summary is None and result is not None:
        summary = result

    return {"name": name, "state": state, "branch": branch, "summary": summary}


def list_jobs(cfg=None):
    cfg = cfg or _cfg()
    waiting, launched, cancelled = _known_names(cfg)
    names = sorted(set(waiting) | set(launched) | cancelled)
    return [status(n, cfg) for n in names]


_REF = re.compile(r"^[A-Za-z0-9._/@^~-]+\Z")
_REL = re.compile(r"^(?!/)(?!.*(?:^|/)\.\.(?:/|\Z))[^\0\n]+\Z")   # relative, no ".." part


def repo_path(path):
    return bool(_REL.match(path)) and ".git" not in pathlib.PurePosixPath(path.casefold()).parts


def _rel_list(v):
    return all(repo_path(x) for x in v.split(",") if x) and bool(v)


def valid_exports(value):
    parts = [x.partition(":") for x in value.split(";") if x.strip()]
    return bool(parts) and all(repo_path(path.strip()) and any(n.strip() for n in names.split(","))
                               for path, _, names in parts)


# worker flags that a job can add, with a test for the value (None: the flag takes no value). Flags that delegate sets
# itself (--repo, --name, --owned, --check, --brief, --brief-file) are not here, so extra_args cannot replace them.
EXTRA_FLAGS = {
    "--effort": lambda v, c: bool(re.fullmatch(r"[a-z]+", v)),
    "--max-turns": lambda v, c: v.isdigit(),
    "--max-min": lambda v, c: v.isdigit(),
    "--check-timeout": lambda v, c: v.isdigit(),
    "--keep-going": None,
    "--keep-worktree": None,
    "--base": lambda v, c: bool(_REF.match(v)) and not v.startswith("-"),
    "--guard-base": lambda v, c: bool(_REF.match(v)) and not v.startswith("-"),
    "--guard": lambda v, c: bool(v.strip()),
    "--link": lambda v, c: _rel_list(v),
    "--sparse": lambda v, c: _rel_list(v),
    "--context": lambda v, c: repo_path(v),
    "--tool": lambda v, c: v in c.tools,
    "--require-exports": lambda v, c: not v.startswith("-") and valid_exports(v),
    "--known-fail": lambda v, c: repo_path(v),
}


def check_extra_args(extra, cfg):
    """extra_args reach the worker command line. Only known flags with checked values pass: a caller must not be able to
    replace the repo or the check, or point the worker at files outside the repo."""
    out, i = [], 0
    while i < len(extra):
        flag = extra[i]
        if not isinstance(flag, str) or flag not in EXTRA_FLAGS:
            raise JobError(f"extra_args: {flag!r} is not an allowed worker flag ({', '.join(sorted(EXTRA_FLAGS))})")
        test = EXTRA_FLAGS[flag]
        if test is None:
            out.append(flag); i += 1; continue
        vals = []
        i += 1
        while i < len(extra) and not (isinstance(extra[i], str) and extra[i].startswith("--")):
            vals.append(extra[i]); i += 1
            if flag != "--context":
                break
        if not vals:
            raise JobError(f"extra_args: {flag} needs a value")
        for v in vals:
            if not isinstance(v, str) or not test(v, cfg):
                raise JobError(f"extra_args: bad value for {flag}: {v!r}")
        out += [flag, *vals]
    return out


def delegate(name, repo, owned, check, brief=None, brief_file=None, guards=(), requires=(), env=None,
             extra_args=(), cfg=None):
    cfg = cfg or _cfg()
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise JobError(f"invalid job name: {name!r}")
    waiting, launched, cancelled = _known_names(cfg)
    if name in waiting or name in launched or name in cancelled:
        raise JobError(f"job already exists: {name}")
    if brief is None and brief_file is None:
        raise JobError("either brief or brief_file is required")
    for field, v in (("owned", owned), ("check", check)):
        if not isinstance(v, str) or not v.strip() or "\0" in v:
            raise JobError(f"{field} must be a non-empty string")
    paths = [p.strip() for p in owned.split(",") if p.strip()]
    if not paths or not all(repo_path(p) for p in paths):
        raise JobError("owned must list repository-relative paths")
    if not isinstance(repo, (str, os.PathLike)) or not (pathlib.Path(repo) / ".git").exists():
        raise JobError(f"repo is not a git checkout: {repo!r}")
    if isinstance(requires, (list, tuple)):
        requires = [os.fspath(r) if isinstance(r, os.PathLike) else r for r in requires]
    for field, v in (("guards", guards), ("requires", requires), ("extra_args", extra_args)):
        if not isinstance(v, (list, tuple)) or not all(isinstance(x, str) and x.strip() and "\0" not in x for x in v):
            raise JobError(f"{field} must be a list of strings")
    if env is not None and not (isinstance(env, dict) and all(isinstance(k, str) and isinstance(x, str) and "\0" not in x
                                                              for k, x in env.items())):
        raise JobError("env must map strings to strings")
    bad = sorted(k for k in (env or {}) if k not in cfg.job_env_allow)
    if bad:
        raise JobError(f"env keys not allowed: {bad} (allowed: {cfg.job_env_allow}; extend job_env_allow in the config file)")

    extra_args = check_extra_args(list(extra_args), cfg)
    briefs = config.ensure_home(cfg.home) / "briefs"
    briefs.mkdir(parents=True, exist_ok=True)
    brief_path = briefs / f"{name}.md"
    if brief_file is not None:
        content = pathlib.Path(brief_file).read_text()
    else:
        content = brief
    if not isinstance(content, str) or not content.strip():
        raise JobError("brief must be a non-empty string")
    # write the brief in one step (atomic)
    fd, tmp = tempfile.mkstemp(dir=str(briefs), prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        os.replace(tmp, str(brief_path))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

    args = ["--owned", owned, "--check", check, "--brief-file", str(brief_path)]
    for g in guards:
        args += ["--guard", g]
    args += extra_args

    # The dispatcher and the worker can each have a different working directory.
    spec = {"name": name, "repo": os.path.abspath(repo), "args": args, "env": dict(env or {}), "requires": [str(r) for r in requires]}

    q = pathlib.Path(cfg.queue_dir)
    q.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(q), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(spec, f)
        os.replace(tmp, str(q / f"{name}.json"))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

    return status(name, cfg)


def wait(names, timeout=3600, cfg=None):
    cfg = cfg or _cfg()
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        raise JobError("timeout must be a number")
    if not math.isfinite(timeout) or timeout < 0:
        raise JobError("timeout must be a finite number of seconds, 0 or more")
    names = list(names or [])
    if not names or not all(isinstance(n, str) and NAME_RE.match(n) for n in names):
        raise JobError("names must be a non-empty list of job names")
    deadline = time.time() + timeout
    while True:
        for n in names:
            st = status(n, cfg)
            if st["state"] in FINISHED:
                return st
        if time.time() >= deadline:
            return None
        time.sleep(1)


def diff(name, cfg=None):
    cfg = cfg or _cfg()
    waiting, launched, cancelled = _known_names(cfg)
    if name not in waiting and name not in launched and name not in cancelled:
        raise _unknown(cfg, name)
    st = status(name, cfg)
    # A branch may have moved since the worker released its checkout. Only use
    # a full object ID from the summary as a Git argument.
    commit = (st["summary"] or {}).get("commit")
    revision = (commit if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit)
                else f"{cfg.branch_prefix}{name}")
    # find the repo from the spec or from the live event
    repo = None
    for p in (waiting.get(name), launched.get(name)):
        if p:
            repo = _spec(p).get("repo") or repo
    out_parts = []
    # the worker commits the owned files at every end: "<agent>: NAME" on pass, "<agent> WIP (STATUS): NAME" if not
    tip = ""
    if repo:
        rc, out = gitsafe.run(["log", "-1", "--format=%s", revision, "--"], cwd=repo, limit=4096)
        tip = out.strip() if rc == 0 else ""
    worker_commit = re.fullmatch(rf"{re.escape(cfg.agent)}(?: WIP \(\w+\))?: {re.escape(name)}", tip) is not None
    if worker_commit:
        rc, out = gitsafe.run(["diff", f"{revision}~1", revision, "--"], cwd=repo)
        if rc == 0:
            out_parts.append(out)
    if (st["state"] != "pass" or not worker_commit) and repo:
        out_parts.append(_worktree_diff(cfg, name, repo))   # uncommitted work (a running job, or anything left after the commit)
    return {"name": name, "diff": "".join(out_parts)}


def _worktree_diff(cfg, name, repo):
    """Uncommitted work in the worktree. The model can write the worktree: git gets the real git folder and no hooks or
    fsmonitor (gitsafe), and new files are read only if they are regular files inside the worktree, with a size cap."""
    wt = pathlib.Path(cfg.home) / "wt" / name
    if not wt.exists():
        return ""
    gd = gitsafe.worktree_gitdir(wt, repo)
    if not gd:
        return "\n(the .git file of the worktree was changed: Turngreen does not run git there)\n"
    rc, out = gitsafe.run(["diff", gitsafe.NO_NESTED, "HEAD"], cwd=wt, gitdir=gd, worktree=wt)
    rc2, others = gitsafe.run(["ls-files", "--others", "--exclude-standard", "-z"], cwd=wt, gitdir=gd, worktree=wt, limit=200_000)
    budget = 4_000_000 - len(out)
    for uf in [x for x in others.split("\0") if x.strip()][:500]:
        out += f"\ndiff --git a/{uf} b/{uf}\n"
        txt = gitsafe.read_regular(wt / uf, wt, limit=max(0, min(1_000_000, budget)))
        out += txt if txt is not None else "(not a regular file in the worktree: not shown)\n"
        budget -= len(txt or "")
        if budget <= 0:
            out += "\n... (more new files: diff cut)\n"; break
    return out


MAX_HINTS = 64_000


def hint(name, text, cfg=None):
    cfg = cfg or _cfg()
    waiting, launched, cancelled = _known_names(cfg)
    if name not in waiting and name not in launched and name not in cancelled:
        raise _unknown(cfg, name)
    hints = pathlib.Path(cfg.home) / "hints"
    hints.mkdir(parents=True, exist_ok=True)
    f = hints / f"{name}.md"
    if not isinstance(text, str) or not text.strip():
        raise JobError("text must be a non-empty string")
    if (f.stat().st_size if f.exists() else 0) + len(text) > MAX_HINTS:
        raise JobError(f"hints for {name} are over {MAX_HINTS} bytes: the worker has not read them yet")
    with open(f, "a") as fh:
        fh.write(text + "\n\n")
    return status(name, cfg)


def cancel(name, cfg=None):
    cfg = cfg or _cfg()
    with job_lock(cfg, name):
        return _cancel(name, cfg)


def _cancel(name, cfg):
    waiting, launched, cancelled = _known_names(cfg)
    if name not in waiting and name not in launched and name not in cancelled:
        raise _unknown(cfg, name)
    st = status(name, cfg)
    if st["state"] in FINISHED:
        raise JobError(f"job {name} is already finished")

    cp = pathlib.Path(cfg.home) / "cancelled"
    cp.mkdir(parents=True, exist_ok=True)
    if name in waiting:
        (cp / name).write_text(waiting[name].read_text())
        waiting[name].unlink()
    elif name in launched:
        # Dispatch records the PID before releasing the lock. A worker blocked
        # on worktree creation might not have written its start event yet.
        live = pathlib.Path(cfg.home) / "live" / f"{name}.jsonl"
        start, _ = _live_head_tail(live)
        launch = _launch_record(cfg, name)
        pid = launch.get("pid") or (start or {}).get("pid")
        run_id = launch.get("run_id")
        if _worker_group(pid, name, run_id):
            try:
                os.killpg(pid, signal.SIGTERM)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and _worker_group(pid, name, run_id):
                    time.sleep(0.05)
                if _worker_group(pid, name, run_id):
                    os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if run_id:
            from turngreen.killable import kill_in_dir
            kill_in_dir(pathlib.Path(cfg.home) / "wt" / name, run_id=run_id)
        (cp / name).write_text("")
    return status(name, cfg)


def retry(name, feedback, cfg=None):
    cfg = cfg or _cfg()
    if not isinstance(feedback, str):
        raise JobError("feedback must be a string")
    st = status(name, cfg)
    if st["state"] not in FINISHED:
        raise JobError(f"job {name} is not finished")
    # root
    m = re.match(r"^(.*?)-r(\d+)$", name)
    root = m.group(1) if m else name
    waiting, launched, cancelled = _known_names(cfg)
    existing = set(waiting) | set(launched) | cancelled
    k = 2
    while f"{root}-r{k}" in existing or (pathlib.Path(cfg.home) / "briefs" / f"{root}-r{k}.md").exists():
        k += 1
    new_name = f"{root}-r{k}"

    # spec: use the launched one before the waiting one
    spec = None
    for p in (launched.get(name), waiting.get(name)):
        if p:
            spec = _spec(p)
            break
    if spec is None:
        marker = _cancelled_marker(cfg, name)
        try:
            spec = json.loads(marker.read_text())
        except Exception:
            raise JobError(f"no spec found for job {name}")

    args = list(spec.get("args", []))
    old_brief = ""
    for flag in ("--brief", "--brief-file"):
        if flag not in args:
            continue
        idx = args.index(flag)
        if idx + 1 == len(args):
            raise JobError(f"missing {flag} value for job {name}")
        value = args[idx + 1]
        if flag == "--brief":
            old_brief = value
        elif os.path.exists(value):
            old_brief = pathlib.Path(value).read_text()
        break
    new_brief = old_brief + "\n\n## Lead feedback on the previous attempt\n\n" + feedback

    briefs = pathlib.Path(cfg.home) / "briefs"
    briefs.mkdir(parents=True, exist_ok=True)
    new_brief_path = briefs / f"{new_name}.md"
    fd, tmp = tempfile.mkstemp(dir=str(briefs), prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(new_brief)
        os.replace(tmp, str(new_brief_path))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

    new_args = []
    i = 0
    while i < len(args):
        if args[i] in ("--brief", "--brief-file") and i + 1 < len(args):
            if "--brief-file" not in new_args:
                new_args += ["--brief-file", str(new_brief_path)]
            i += 2
            continue
        new_args.append(args[i])
        i += 1
    if "--brief-file" not in new_args:
        new_args += ["--brief-file", str(new_brief_path)]

    q = pathlib.Path(cfg.queue_dir)
    q.mkdir(parents=True, exist_ok=True)
    new_spec = {"name": new_name, "repo": spec.get("repo", ""), "args": new_args,
                "env": {k: v for k, v in (spec.get("env", {}) or {}).items() if k in cfg.job_env_allow},
                "requires": list(spec.get("requires", []) or [])}
    fd, tmp = tempfile.mkstemp(dir=str(q), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(new_spec, f)
        os.replace(tmp, str(q / f"{new_name}.json"))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

    return status(new_name, cfg)


# ---------- CLI ----------

def _print(obj):
    print(json.dumps(obj))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="turngreen.jobs")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_del = sub.add_parser("delegate")
    p_del.add_argument("--name", required=True)
    p_del.add_argument("--repo", required=True)
    p_del.add_argument("--owned", required=True)
    p_del.add_argument("--check", required=True)
    grp = p_del.add_mutually_exclusive_group()
    grp.add_argument("--brief")
    grp.add_argument("--brief-file")
    p_del.add_argument("--guard", action="append", default=[])
    p_del.add_argument("--requires", action="append", default=[])
    p_del.add_argument("--env", action="append", default=[])
    p_del.add_argument("extra", nargs=argparse.REMAINDER)

    p_st = sub.add_parser("status"); p_st.add_argument("name")
    p_ls = sub.add_parser("list")
    p_wa = sub.add_parser("wait")
    p_wa.add_argument("names", nargs="+")
    p_wa.add_argument("--timeout", type=float, default=3600)
    p_di = sub.add_parser("diff"); p_di.add_argument("name")
    p_hi = sub.add_parser("hint"); p_hi.add_argument("name"); p_hi.add_argument("text")
    p_ca = sub.add_parser("cancel"); p_ca.add_argument("name")
    p_re = sub.add_parser("retry"); p_re.add_argument("name"); p_re.add_argument("--feedback", required=True)

    if argv is None:
        argv = sys.argv[1:]
    argv = list(argv)
    fixed = []
    i = 0
    while i < len(argv):
        if argv[i] == "--name" and i + 1 < len(argv) and argv[i+1].startswith("-"):
            fixed.append("--name=" + argv[i+1]); i += 2; continue
        fixed.append(argv[i]); i += 1
    args = ap.parse_args(fixed)
    try:
        if args.cmd == "delegate":
            extra = list(args.extra or [])
            if extra and extra[0] == "--":
                extra = extra[1:]
            env = {}
            for kv in args.env:
                if "=" not in kv:
                    raise JobError(f"bad --env {kv!r}; expected K=V")
                k, v = kv.split("=", 1)
                env[k] = v
            out = delegate(args.name, args.repo, args.owned, args.check, brief=args.brief,
                           brief_file=args.brief_file, guards=args.guard, requires=args.requires,
                           env=env, extra_args=extra)
            _print(out); return 0
        if args.cmd == "status":
            _print(status(args.name)); return 0
        if args.cmd == "list":
            _print({"jobs": list_jobs()}); return 0
        if args.cmd == "wait":
            out = wait(args.names, timeout=args.timeout)
            if out is None:
                _print({"timeout": True}); return 1
            _print(out); return 0
        if args.cmd == "diff":
            _print(diff(args.name)); return 0
        if args.cmd == "hint":
            _print(hint(args.name, args.text)); return 0
        if args.cmd == "cancel":
            _print(cancel(args.name)); return 0
        if args.cmd == "retry":
            _print(retry(args.name, args.feedback)); return 0
    except JobError as e:
        _print({"error": str(e)}); return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
