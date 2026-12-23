"""Process and memory facts that differ between Linux and macOS. Linux reads /proc. macOS asks ps and vm_stat."""
import pathlib, re, subprocess, sys


def cmdline(pid):
    """The argument list of a process, or [] if it does not exist or cannot be read."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return []
    if pid <= 0:
        return []
    proc = pathlib.Path(f"/proc/{pid}/cmdline")
    if sys.platform.startswith("linux") or proc.exists():
        try:
            return [a.decode(errors="replace") for a in proc.read_bytes().split(b"\0") if a]
        except OSError:
            return []
    try:   # macOS: ps gives one string. Job names have no spaces (jobs.NAME_RE), so a split is enough to find `--name <job>`
        r = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    return r.stdout.split() if r.returncode == 0 else []


def matches_run(pid, run_id):
    """Linux exposes the initial environment set by the dispatcher. Fail closed if unreadable."""
    if not run_id or not sys.platform.startswith("linux"):
        return True  # legacy launch records and macOS have no marker to check
    try:
        env = pathlib.Path(f"/proc/{pid}/environ").read_bytes()
        return f"GATEHOUSE_RUN_ID={run_id}".encode() in env.split(b"\0")
    except OSError:
        return False


def mem_available_gb():
    """Memory that new processes can use, in GB. inf if unknown (the memory brake then never stops a launch)."""
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable"):
                return int(line.split()[1]) / 1048576
    except OSError:
        pass
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5).stdout
            page = int(re.search(r"page size of (\d+) bytes", out).group(1))
            pages = sum(int(m.group(1)) for k in ("free", "inactive", "speculative", "purgeable")
                        for m in [re.search(rf"Pages {k}:\s+(\d+)", out)] if m)
            return pages * page / 2**30
        except Exception:
            pass
    return float("inf")
