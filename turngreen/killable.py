"""Run commands in separate process groups and stop their children on timeout.

Children that start new sessions can keep output pipes open after the group exits.
On Linux, look for remaining pipe holders in /proc. Bound the final read on all systems.
"""
import os, signal, subprocess
from turngreen import osutil

DRAIN_S = 10   # how long the read after a kill may take before the pipes are abandoned


def _pipe_ids(p):
    ids = set()
    for f in (p.stdout, p.stderr):
        try:
            ids.add(f"pipe:[{os.fstat(f.fileno()).st_ino}]")
        except (OSError, ValueError, AttributeError):
            pass
    return ids


def _pipe_holders(ids):
    """Pids (not ours) that have one of the pipes open. Linux only: elsewhere there is no /proc and the result is empty."""
    found, me = set(), os.getpid()
    if not ids or not os.path.isdir("/proc"):
        return found
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == me:
            continue
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    if os.readlink(f"/proc/{pid}/fd/{fd}") in ids:
                        found.add(int(pid)); break
                except OSError:
                    continue
        except OSError:
            continue
    return found


def _kill_tree(p, ids):
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    for pid in _pipe_holders(ids):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


# Live children of run(), by pid: each sits in its OWN session (start_new_session), so a signal to the caller's process group does
# not reach them. kill_all() ends them all; the worker calls it on SIGTERM (a cancelled job left its check running before).
ACTIVE = {}


def kill_all():
    """Kill every child process tree that run() started and that is still running (with the processes holding its pipes)."""
    for pid, (p, ids) in list(ACTIVE.items()):
        try:
            _kill_tree(p, ids)
        except Exception:
            pass
        ACTIVE.pop(pid, None)


def kill_in_dir(path, run_id=None):
    """Linux: kill every process of this user whose working directory is inside path (a job's worktree). Catches processes that
    left the killed groups. Returns the pids signalled. Does nothing where /proc is missing."""
    root = os.path.realpath(path); hit = []
    proc = "/proc"
    if not os.path.isdir(proc):
        return hit
    keep, pid = set(), os.getpid()          # never the caller or its ancestors (e.g. a shell that cd'ed into the worktree)
    while pid > 1 and pid not in keep:
        keep.add(pid)
        try:
            pid = int(open(os.path.join(proc, str(pid), "stat")).read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    for d in os.listdir(proc):
        if not d.isdigit() or int(d) in keep:
            continue
        try:
            if os.stat(os.path.join(proc, d)).st_uid != os.getuid():
                continue
            cwd = os.path.realpath(os.readlink(os.path.join(proc, d, "cwd")))
        except OSError:
            continue
        if cwd == root or cwd.startswith(root + os.sep):
            try:
                if run_id and not osutil.matches_run(d, run_id):
                    continue
                os.kill(int(d), signal.SIGKILL); hit.append(int(d))
            except OSError:
                pass
    return hit


def run(cmd, cwd=None, timeout=None, shell=None, text=True):
    shell = isinstance(cmd, str) if shell is None else shell
    p = subprocess.Popen(cmd, cwd=cwd, shell=shell, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=text, start_new_session=True)
    ids = _pipe_ids(p)
    ACTIVE[p.pid] = (p, ids)
    try:
        return _wait(p, ids, cmd, timeout)
    finally:
        ACTIVE.pop(p.pid, None)


def _wait(p, ids, cmd, timeout):
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(p, ids)
        try:
            out, err = p.communicate(timeout=DRAIN_S)
        except subprocess.TimeoutExpired:   # something we could not kill still holds a pipe: give up on the rest of the output
            _kill_tree(p, ids)
            for f in (p.stdout, p.stderr):
                try:
                    f.close()
                except OSError:
                    pass
            p.wait(timeout=DRAIN_S)
            out, err = "", "(output lost: a process outside the killed group kept the pipe open)"
        raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=err)
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)
