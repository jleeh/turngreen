#!/usr/bin/env python3
"""Queue dispatcher for turngreen. See tests/test_dispatch.py for the spec."""
import argparse
import fcntl
import json
import os
import pathlib
import secrets
import subprocess
import sys
import time

import turngreen.config as config
import turngreen.jobs as jobs
import turngreen.osutil as osutil


def load_cfg():
    return config.load()


def _run_alive(f):
    """A live log is a running run if it has no end event and the process ID (pid) in its start event is alive. This reads
    only the first line and the last 4 KB. Live logs hold every streamed delta, so they can be large."""
    try:
        with open(f, "rb") as fh:
            first = fh.readline()
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 4096))
            tail = fh.read()
    except OSError:
        return False
    if b'"type": "end"' in tail:
        return False
    try:
        start = json.loads(first)
        pid = int(start["pid"]) if start.get("type") == "start" else None
    except Exception:
        return False
    if pid is None or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def running_count(cfg):
    live = pathlib.Path(cfg.home) / "live"
    names = {f.stem for f in live.glob("*.jsonl") if _run_alive(f)}
    for record in (live.parent / "logs").glob("*.worker.json"):
        name = record.name.removesuffix(".worker.json")
        if name not in names and not (live / f"{name}.jsonl").exists():
            pid = jobs._launch_record(cfg, name).get("pid")
            if jobs._is_worker(pid, name):
                names.add(name)
    return len(names)


def mem_available_gb():
    return osutil.mem_available_gb()


def spec_problem(t):
    """Why a queue spec cannot launch, or "" if it can."""
    if not isinstance(t, dict):
        return "not a JSON object"
    if not isinstance(t.get("name"), str) or not jobs.NAME_RE.match(t["name"]):
        return "invalid name"
    if not isinstance(t.get("repo"), str) or not os.path.isdir(t["repo"]):
        return "repo is not a folder"
    if not isinstance(t.get("args", []), list) or not all(isinstance(x, str) and "\0" not in x for x in t.get("args", [])):
        return "args must be a list of strings"
    requires = t.get("requires", [])
    if not isinstance(requires, list) or not all(isinstance(r, str) and r and "\0" not in r for r in requires):
        return "requires must be a list of paths"
    env = t.get("env") or {}
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, (str, int, float)) and "\0" not in str(v)
                                            for k, v in env.items()):
        return "env must map strings to strings"
    return ""


def log(cfg, *a):
    q = pathlib.Path(cfg.queue_dir)
    q.mkdir(parents=True, exist_ok=True)
    with open(q / "dispatch.log", "a") as f:
        f.write(time.strftime("%H:%M:%S ") + " ".join(map(str, a)) + "\n")


def cap(cfg):
    try:
        p = pathlib.Path(cfg.max_runs_file)
        if p.exists():
            v = int(p.read_text().strip())
            return v
    except Exception:
        pass
    return int(cfg.max_runs)


def specs(cfg):
    q = pathlib.Path(cfg.queue_dir)
    waiting = []
    for p in q.glob("*.json"):
        if p.name.startswith(".tmp-"):
            continue  # delegate and retry publish a spec by renaming it
        try:
            waiting.append((p.stat().st_mtime, p))
        except FileNotFoundError:
            continue  # cancelled while listing the queue
    return [p for _, p in sorted(waiting)]


def one_pass(cfg, once=False):
    q = pathlib.Path(cfg.queue_dir)
    logs = pathlib.Path(cfg.home) / "logs"
    launched = q / "launched"
    config.ensure_home(cfg.home)
    logs.mkdir(parents=True, exist_ok=True)
    launched.mkdir(parents=True, exist_ok=True)

    waiting = specs(cfg)
    ready = []
    left = len(waiting)
    for p in waiting:
        try:
            t = json.loads(p.read_text())
        except Exception:
            continue
        why = spec_problem(t)
        if why:
            rejected = q / "rejected"; rejected.mkdir(exist_ok=True)
            p.rename(rejected / p.name)
            left -= 1
            log(cfg, f"{p.name}: rejected ({why}), moved to {rejected}")
            continue
        if all(os.path.exists(r) for r in t.get("requires", [])):
            ready.append((p, t))

    n = running_count(cfg)
    c = cap(cfg)
    for p, t in ready:
        if n >= c:
            break
        avail = mem_available_gb()          # check again before every launch: each run adds the memory of its own checks
        if avail < cfg.min_free_gb:
            log(cfg, f"memory brake: {avail:.1f} GB available, not launching")
            break
        name = t["name"]
        repo = t["repo"]
        args = t.get("args", [])
        spec_env = t.get("env", {}) or {}
        dropped = sorted(k for k in spec_env if k not in cfg.job_env_allow)
        if dropped:      # the spec env reaches the unsandboxed worker: pass only allow-listed keys (see config.JOB_ENV_ALLOW)
            log(cfg, f"{t['name']}: dropped env keys {dropped}")
        applied = {k: str(v) for k, v in spec_env.items() if k in cfg.job_env_allow}
        # TURNGREEN_JOB_ENV tells the worker which keys the JOB set, for example so that it never sends the API key to a
        # server URL that a job chose
        run_id = secrets.token_hex(16)
        env = dict(os.environ, **applied, TURNGREEN_JOB_ENV=",".join(sorted(applied)), TURNGREEN_RUN_ID=run_id)
        with jobs.job_lock(cfg, name):
            if not p.exists() or (logs.parent / "cancelled" / name).exists():
                continue
            with open(logs / f"{name}.result.json", "w") as lf:
                argv = list(cfg.worker_cmd) + ["--repo", repo, "--name", name] + list(args)
                worker = subprocess.Popen(argv, cwd=repo, env=env, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)
            (logs / f"{name}.worker.json").write_text(json.dumps({"pid": worker.pid, "run_id": run_id}))
            p.rename(launched / p.name)
        n += 1
        left -= 1
        log(cfg, "launched", name, f"(running {n}/{c}, waiting {left})")
        time.sleep(cfg.stagger_s)

    remaining = len(specs(cfg))
    low = q / "LOW"
    if remaining < 2:
        low.write_text(time.strftime("%H:%M"))
    else:
        low.unlink(missing_ok=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    cfg = load_cfg()
    q = pathlib.Path(cfg.queue_dir)
    q.mkdir(parents=True, exist_ok=True)

    if args.once:
        one_pass(cfg, once=True)
        return 0

    # persistent mode: one instance only
    # The lock ends with the process, also after a crash or a reboot. The pid in the file is only for people.
    with open(q / "dispatch.pid", "a+") as pid_file:
        try:
            fcntl.flock(pid_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("already running")
            return 0
        pid_file.truncate(0); pid_file.write(str(os.getpid())); pid_file.flush()
        while True:
            try:
                one_pass(cfg)
            except Exception as e:
                print(f"error: {e}", file=sys.stderr)
            time.sleep(20)


if __name__ == "__main__":
    sys.exit(main())
