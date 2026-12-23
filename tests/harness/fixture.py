"""Temporary environment for worker runs: a temp HOME, a git repo with a tiny Python project, and the worker command.

Fixture project (all Python, so Node is not needed):
    calc.py        add() is BROKEN (a - b), mul() is correct
    check_add.py   the task check: prints "FAIL add" and exits 1 until add is fixed
    guard_mul.py   a do-not-break guard: prints "FAIL mul" if mul breaks
    guard_pre.py   a guard that ALWAYS fails ("FAIL pre", exit 1) and adds "FAIL mul" if mul breaks: only the names show the difference
The worker under test is GATEHOUSE_WORKER_CMD (shell words). The default is "<python> -m gatehouse.worker", run from the repo root.
"""
import json, os, pathlib, shlex, shutil, subprocess, sys, tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
PY = sys.executable
CALC_BROKEN = "def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a * b\n"
CALC_FIXED = "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n"
CHECK_ADD = ("import sys\nsys.path.insert(0, '.')\nfrom calc import add\n"
             "ok = add(2, 3) == 5\nprint('ok add' if ok else 'FAIL add: add(2, 3) != 5')\nsys.exit(0 if ok else 1)\n")
GUARD_PRE = ("import sys\nsys.path.insert(0, '.')\nfrom calc import mul\nprint('FAIL pre: a failure that predates the task')\n"
             "if mul(2, 3) != 6: print('FAIL mul: mul(2, 3) != 6')\nsys.exit(1)\n")
GUARD_MUL = ("import sys\nsys.path.insert(0, '.')\nfrom calc import mul\n"
             "ok = mul(2, 3) == 6\nprint('ok mul' if ok else 'FAIL mul: mul(2, 3) != 6')\nsys.exit(0 if ok else 1)\n")


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, capture_output=True, text=True)


class Env:
    def __init__(self, calc=CALC_BROKEN):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="gatehouse-test-"))
        self.home = self.tmp / "home"; self.home.mkdir()
        self.gh = self.home / ".gatehouse"
        self.repo = self.tmp / "repo"; self.repo.mkdir()
        (self.repo / "calc.py").write_text(calc)
        (self.repo / "check_add.py").write_text(CHECK_ADD)
        (self.repo / "guard_mul.py").write_text(GUARD_MUL)
        (self.repo / "guard_pre.py").write_text(GUARD_PRE)
        git(self.repo, "init", "-q", "-b", "master"); git(self.repo, "add", "-A"); git(self.repo, "commit", "-qm", "init")

    def env(self, url, **extra):
        e = dict(os.environ, HOME=str(self.home), GATEHOUSE_URL=url, GATEHOUSE_HOME=str(self.gh),
                 PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
        e.setdefault("ASDF_DATA_DIR", os.path.expanduser("~/.asdf"))
        e.update({k: str(v) for k, v in extra.items()})
        return e

    def worker_cmd(self):
        cmd = os.environ.get("GATEHOUSE_WORKER_CMD")
        return shlex.split(cmd) if cmd else [PY, "-m", "gatehouse.worker"]

    def run(self, url, name, args=(), timeout=180, **env):
        argv = self.worker_cmd() + ["--repo", str(self.repo), "--name", name, "--owned", "calc.py",
                                    "--check", f"{PY} check_add.py", "--brief", "Fix add() in calc.py.", *args]
        p = subprocess.run(argv, cwd=str(ROOT), env=self.env(url, **env), capture_output=True, text=True, timeout=timeout)
        out = p.stdout.strip().splitlines()
        try:
            summary = json.loads(out[-1]) if out else {}
        except json.JSONDecodeError:
            summary = {}
        return p.returncode, summary, p

    def live_events(self, name):
        f = self.gh / "live" / f"{name}.jsonl"
        return [json.loads(l) for l in f.read_text().splitlines() if l.strip()] if f.exists() else []

    def worktree(self, name):
        return self.gh / "wt" / name

    def cleanup(self):
        for wt in (self.gh / "wt").glob("*") if (self.gh / "wt").exists() else []:
            git(self.repo, "worktree", "remove", "--force", str(wt))
        shutil.rmtree(self.tmp, ignore_errors=True)
