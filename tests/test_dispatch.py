"""turngreen.dispatch: the queue dispatcher, with config (no hardcoded paths), and `--once` (one scheduling pass, then exit).
A queue spec is {"name", "repo", "args": [...worker args...], "env": {...}, "requires": [paths]}. The oldest (by mtime) runs first.
A running run is a live/<name>.jsonl file with no "end" event and a start pid that is alive. The dispatcher does not use pgrep, so this works for any worker command."""
import json, os, pathlib, shutil, subprocess, sys, tempfile, time, unittest
from tests.harness.fixture import ROOT, PY

FAKE_WORKER = '''import json, os, sys, time, pathlib
a = sys.argv; name = a[a.index("--name") + 1]
live = pathlib.Path(os.environ["TURNGREEN_HOME"]) / "live"; live.mkdir(parents=True, exist_ok=True)
(live / f"{name}.jsonl").write_text(json.dumps({"t": time.time(), "type": "start", "name": name, "pid": os.getpid()}) + "\\n")
print(json.dumps({"argv": a[1:], "cwd": os.getcwd(), "env_x": os.environ.get("TURNGREEN_MODEL")}), flush=True)
time.sleep(30)
'''


class Dispatch(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="turngreen-test-"))
        self.gh = self.tmp / "gh"; self.q = self.tmp / "queue"; (self.q / "launched").mkdir(parents=True)
        (self.gh / "logs").mkdir(parents=True)
        self.repo = self.tmp / "repo"; self.repo.mkdir()
        (self.tmp / "fake_worker.py").write_text(FAKE_WORKER)

    def tearDown(self):
        for f in (self.gh / "live").glob("*.jsonl") if (self.gh / "live").exists() else []:
            try:
                os.kill(json.loads(f.read_text().splitlines()[0])["pid"], 9)
            except Exception:
                pass

    def spec(self, name, age, **kw):
        p = self.q / f"{name}.json"
        p.write_text(json.dumps({"name": name, "repo": str(self.repo), "args": ["--owned", "a.py"], **kw}))
        t = time.time() - age; os.utime(p, (t, t))

    def dispatch(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("TURNGREEN_")}
        env.update(HOME=str(self.tmp), PYTHONPATH=str(ROOT), TURNGREEN_HOME=str(self.gh), TURNGREEN_QUEUE=str(self.q),
                   TURNGREEN_MAX_RUNS_FILE=str(self.tmp / "no-such-file"), TURNGREEN_STAGGER_S="0", TURNGREEN_MIN_FREE_GB="0",
                   TURNGREEN_WORKER_CMD=f"{PY} {self.tmp / 'fake_worker.py'}")
        env.update({k: str(v) for k, v in extra.items()})
        r = subprocess.run([PY, "-m", "turngreen.dispatch", "--once"], cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60)
        time.sleep(1.0)   # let the fake workers write their start events
        return r

    def waiting(self):
        return sorted(p.stem for p in self.q.glob("*.json"))

    def test_launches_up_to_cap_oldest_first(self):
        self.spec("a", 300); self.spec("b", 200); self.spec("c", 100)
        r = self.dispatch(TURNGREEN_MAX_RUNS=2)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        self.assertEqual(self.waiting(), ["c"])
        self.assertEqual(sorted(p.stem for p in (self.q / "launched").glob("*.json")), ["a", "b"])
        res = json.loads((self.gh / "logs" / "a.result.json").read_text().splitlines()[0])
        self.assertEqual(res["argv"][:4], ["--repo", str(self.repo), "--name", "a"])
        self.assertEqual(res["argv"][4:], ["--owned", "a.py"])
        self.assertEqual(os.path.realpath(res["cwd"]), os.path.realpath(self.repo))
        self.assertIn("launched a", (self.q / "dispatch.log").read_text())
        self.assertTrue((self.q / "LOW").exists(), "fewer than 2 waiting -> LOW marker for the lead's watcher")

    def test_running_runs_count_against_cap(self):
        self.spec("a", 300); self.dispatch(TURNGREEN_MAX_RUNS=1)
        self.spec("b", 100)
        self.dispatch(TURNGREEN_MAX_RUNS=1)
        self.assertEqual(self.waiting(), ["b"], "a is still running: no slot for b")

    def test_cancel_after_scanning_before_launch(self):
        from unittest import mock
        from turngreen import config, dispatch, jobs
        self.spec("gone", 5)
        cfg = config.Config(home=self.gh, queue_dir=self.q, max_runs_file=self.tmp / "slots",
                            max_runs=1, min_free_gb=0, worker_cmd=[PY], job_env_allow=[], stagger_s=0,
                            branch_prefix="test/")

        def cancel_first():
            jobs.cancel("gone", cfg)
            return 1

        with mock.patch.object(dispatch, "mem_available_gb", side_effect=cancel_first), \
                mock.patch.object(dispatch.subprocess, "Popen") as launch:
            dispatch.one_pass(cfg)
            launch.assert_not_called()

    def test_initializing_worker_occupies_a_slot(self):
        from turngreen import config, dispatch, osutil
        worker = subprocess.Popen([PY, "-c", "import time; time.sleep(30)", "--name", "early"])
        try:
            deadline = time.time() + 5   # Linux can show an empty command line for a moment after the start
            while "early" not in osutil.cmdline(worker.pid) and time.time() < deadline:
                time.sleep(0.01)
            (self.gh / "logs/early.worker.json").write_text(json.dumps({"pid": worker.pid}))
            self.assertEqual(dispatch.running_count(config.Config(home=self.gh)), 1)
        finally:
            worker.kill()
            worker.wait()

    def test_ended_runs_free_their_slot(self):
        self.spec("a", 300); self.dispatch(TURNGREEN_MAX_RUNS=1)
        with open(self.gh / "live" / "a.jsonl", "a") as f:
            f.write(json.dumps({"t": time.time(), "type": "end", "status": "pass"}) + "\n")
        self.spec("b", 100)
        self.dispatch(TURNGREEN_MAX_RUNS=1)
        self.assertEqual(self.waiting(), [])

    def test_requires_holds_a_job(self):
        dep = self.tmp / "dep.done"
        self.spec("a", 300, requires=[str(dep)]); self.spec("b", 100)
        self.dispatch(TURNGREEN_MAX_RUNS=5)
        self.assertEqual(self.waiting(), ["a"])
        dep.write_text("x"); self.dispatch(TURNGREEN_MAX_RUNS=5)
        self.assertEqual(self.waiting(), [])

    def test_bad_specs_do_not_block_ready_jobs_or_launch_temporary_files(self):
        (self.q / "bad.json").write_text("[]")
        self.spec("bad-deps", 300, requires=[None])
        self.spec("good", 100)
        temp = self.q / ".tmp-123.json"
        temp.write_text(json.dumps({"name": "unfinished", "repo": str(self.repo)}))
        r = self.dispatch(TURNGREEN_MAX_RUNS=5)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        self.assertEqual(sorted(p.stem for p in (self.q / "rejected").glob("*.json")), ["bad", "bad-deps"])
        self.assertEqual([p.stem for p in (self.q / "launched").glob("*.json")], ["good"])
        self.assertTrue(temp.exists())

    def test_stale_pid_file_does_not_block_a_start(self):
        import fcntl
        from unittest import mock
        import turngreen.dispatch as d
        q = pathlib.Path(tempfile.mkdtemp(prefix="turngreen-test-")); self.addCleanup(shutil.rmtree, q, ignore_errors=True)
        (q / "dispatch.pid").write_text(str(os.getpid()))   # a pid that is alive, as after a crash and pid reuse
        cfg = mock.Mock(queue_dir=str(q))
        with mock.patch.object(d, "load_cfg", return_value=cfg), mock.patch.object(sys, "argv", ["dispatch"]), \
                mock.patch.object(d.time, "sleep", side_effect=KeyboardInterrupt), mock.patch.object(d, "one_pass") as one_pass:
            with self.assertRaises(KeyboardInterrupt):
                d.main()
            one_pass.assert_called_once()
            with open(q / "dispatch.pid") as other:       # a second dispatcher while the first holds the lock
                fcntl.flock(other, fcntl.LOCK_EX)
                self.assertEqual(d.main(), 0)
            one_pass.assert_called_once()

    def test_job_env_passed(self):
        # keys on the allow-list pass and the others are dropped (the spec env reaches the unsandboxed worker: LD_PRELOAD, TURNGREEN_BWRAP...)
        self.spec("a", 300, env={"TURNGREEN_MODEL": "yes", "LD_PRELOAD": "/x.so"}); self.dispatch(TURNGREEN_MAX_RUNS=1)
        self.assertEqual(json.loads((self.gh / "logs" / "a.result.json").read_text().splitlines()[0])["env_x"], "yes")

    def test_memory_brake(self):
        self.spec("a", 300)
        self.dispatch(TURNGREEN_MAX_RUNS=5, TURNGREEN_MIN_FREE_GB=10_000_000)
        self.assertEqual(self.waiting(), ["a"])
        self.assertIn("memory brake", (self.q / "dispatch.log").read_text())

    def test_max_runs_file_wins(self):
        (self.tmp / "MAXRUNS").write_text("1\n")
        self.spec("a", 300); self.spec("b", 200); self.spec("c", 100)
        self.dispatch(TURNGREEN_MAX_RUNS=5, TURNGREEN_MAX_RUNS_FILE=self.tmp / "MAXRUNS")
        self.assertEqual(self.waiting(), ["b", "c"])


if __name__ == "__main__":
    unittest.main()
