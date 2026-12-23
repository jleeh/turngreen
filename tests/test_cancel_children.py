"""A cancelled job must not leave its check running. Checks run in their own sessions (so a timeout can kill the whole tree), which
also puts them outside the worker's process group: killable tracks them, the worker kills them on SIGTERM, and cancel sweeps the
job's worktree for anything left."""
import os, pathlib, signal, subprocess, sys, tempfile, threading, time, unittest
import gatehouse.killable as k
from tests.harness.fixture import Env, git
from tests.harness.mockllm import MockLLM


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:   # a zombie is dead for our purpose
        return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


class KillAll(unittest.TestCase):
    def test_kill_all_ends_a_running_child(self):
        res = {}
        t = threading.Thread(target=lambda: res.setdefault("r", k.run("sleep 30", timeout=60)))
        t.start()
        deadline = time.time() + 5
        while not k.ACTIVE and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(k.ACTIVE, "run() registers its child")
        t0 = time.time(); k.kill_all(); t.join(10)
        self.assertFalse(t.is_alive()); self.assertLess(time.time() - t0, 10)
        self.assertEqual(k.ACTIVE, {})


@unittest.skipUnless(os.path.isdir("/proc"), "needs /proc")
class KillInDir(unittest.TestCase):
    def test_cancel_requires_the_dispatched_run_and_group_leader(self):
        from gatehouse import jobs
        from unittest import mock
        with mock.patch.object(jobs.osutil, "cmdline", return_value=["worker", "--name", "demo"]), \
             mock.patch.object(os, "getpgid", return_value=42) as group, \
             mock.patch.object(pathlib.Path, "read_bytes", return_value=b"GATEHOUSE_RUN_ID=abc\0"):
            self.assertFalse(jobs._worker_group(42, "demo", "different"))
            self.assertTrue(jobs._worker_group(42, "demo", "abc"))
            group.return_value = 41
            self.assertFalse(jobs._worker_group(42, "demo", "abc"))

    def test_cancel_sweep_leaves_unrelated_process_in_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            other = subprocess.Popen(["sleep", "30"], cwd=tmp)
            owned = subprocess.Popen(["sleep", "30"], cwd=tmp, env=dict(os.environ, GATEHOUSE_RUN_ID="one"))
            try:
                self.assertEqual(k.kill_in_dir(tmp, run_id="one"), [owned.pid])
                self.assertIsNone(other.poll())
            finally:
                for p in (other, owned):
                    p.kill()
                    p.wait()

    def test_kills_only_processes_inside_the_dir(self):
        tmp = pathlib.Path(tempfile.mkdtemp()); inside = tmp / "wt" / "job"; inside.mkdir(parents=True); outside = tmp / "other"; outside.mkdir()
        a = subprocess.Popen(["sleep", "30"], cwd=inside); b = subprocess.Popen(["sleep", "30"], cwd=outside)
        try:
            hit = k.kill_in_dir(tmp / "wt" / "job")
            a.wait(5)
            self.assertIn(a.pid, hit)
            self.assertIsNone(b.poll(), "a process outside the dir keeps running")
        finally:
            for p in (a, b):
                p.kill()


@unittest.skipUnless(os.path.isdir("/proc"), "needs /proc")
class WorkerSigterm(unittest.TestCase):
    def test_sigterm_kills_the_running_check(self):
        env = Env()
        tag = f"slowcheck{os.getpid()}"
        # the check starts a GRANDCHILD (like a test runner under a gate script); with no pid namespace in the sandbox, the
        # sandbox's parent-death signal reaches only its direct child, so the grandchild outlived the worker before this fix
        (env.repo / f"{tag}.py").write_text("import time\ntime.sleep(120)\n")
        (env.repo / "gate_wrapper.py").write_text(f"import subprocess, sys\nsubprocess.run([sys.executable, '{tag}.py'])\n")
        git(env.repo, "add", "-A"); git(env.repo, "commit", "-qm", "slow check")
        env.gh.mkdir(parents=True, exist_ok=True)
        (env.gh / "config.toml").write_text(f'[sandbox.repos]\n"{env.repo}" = "nopid"\n\n[sandbox.profiles.nopid]\npid = false\n')
        llm = MockLLM([])
        try:
            argv = env.worker_cmd() + ["--repo", str(env.repo), "--name", "c1", "--owned", "calc.py",
                                       "--check", f"{sys.executable} gate_wrapper.py", "--brief", "x"]
            w = subprocess.Popen(argv, cwd=str(pathlib.Path(__file__).resolve().parents[1]), env=env.env(llm.url),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
            def find():
                for d in os.listdir("/proc"):
                    if d.isdigit():
                        try:
                            argv = pathlib.Path(f"/proc/{d}/cmdline").read_bytes().split(b"\0")
                        except OSError:
                            continue
                        if any(a.endswith(f"{tag}.py".encode()) for a in argv) and b"python" in argv[0]:
                            return int(d)
            deadline = time.time() + 60; check_pid = None
            while check_pid is None and time.time() < deadline:
                check_pid = find(); time.sleep(0.2)
            self.assertIsNotNone(check_pid, "the baseline check started")
            self.assertTrue(alive(check_pid))
            os.killpg(w.pid, signal.SIGTERM)    # what cancel does
            w.wait(30)
            deadline = time.time() + 10
            while alive(check_pid) and time.time() < deadline:
                time.sleep(0.2)
            self.assertFalse(alive(check_pid), "the check survived the worker's SIGTERM")
        finally:
            llm.close(); env.cleanup()


if __name__ == "__main__":
    unittest.main()
