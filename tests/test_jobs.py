"""turngreen.jobs: the lead's API over the file queue. There is no database. The queue dir, queue/launched/, live/<name>.jsonl and
logs/<name>.result.json already hold the state of every job. So the API and hand-written queue specs share one scheduler (turngreen.dispatch).

CLI (every command prints ONE JSON object on stdout. Exit 0 means ok, 1 means the wait timed out, 2 means a usage or state error with {"error": ...}):
    python -m turngreen.jobs delegate --name N --repo DIR --owned a,b --check CMD (--brief TEXT | --brief-file F)
                                      [--guard CMD]... [--requires PATH]... [--env K=V]... [-- extra worker args]
    python -m turngreen.jobs status N | list | wait N... [--timeout S] | diff N | hint N TEXT | cancel N | retry N --feedback TEXT
"""
import json, os, pathlib, signal, subprocess, time, unittest
from tests.harness.fixture import Env, ROOT, PY, git
from tests.harness.mockllm import MockLLM

FIX = {"name": "replace_in_file", "args": {"path": "calc.py", "old": "return a - b", "new": "return a + b"}}
WRONG = {"name": "replace_in_file", "args": {"path": "calc.py", "old": "return a - b", "new": "return a * b"}}
FINISH = {"name": "finish", "args": {}}

FAKE_WORKER = '''import json, os, sys, time, pathlib
a = sys.argv; name = a[a.index("--name") + 1]
live = pathlib.Path(os.environ["TURNGREEN_HOME"]) / "live"; live.mkdir(parents=True, exist_ok=True)
(live / f"{name}.jsonl").write_text(json.dumps({"t": time.time(), "type": "start", "name": name, "pid": os.getpid()}) + "\\n")
time.sleep(60)
'''


class Jobs(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.q = self.env.tmp / "queue"
        self.llm = None
        self.url = "http://127.0.0.1:9"     # nothing listens here: only the e2e tests start a mock model

    def tearDown(self):
        live = self.env.gh / "live"
        for f in live.glob("*.jsonl") if live.exists() else []:
            try:
                ev = json.loads(f.read_text().splitlines()[0])
                if ev.get("type") == "start":
                    os.killpg(ev["pid"], signal.SIGKILL)
            except Exception:
                pass
        if self.llm:
            self.llm.close()
        self.env.cleanup()

    def e(self, **extra):
        return self.env.env(self.url, TURNGREEN_QUEUE=self.q, TURNGREEN_MAX_RUNS_FILE=self.env.tmp / "no-such-file",
                            TURNGREEN_STAGGER_S=0, TURNGREEN_MIN_FREE_GB=0, TURNGREEN_MAX_RUNS=4, **extra)

    def jobs(self, *args, timeout=150, **extra):
        p = subprocess.run([PY, "-m", "turngreen.jobs", *map(str, args)], cwd=str(ROOT), env=self.e(**extra),
                           capture_output=True, text=True, timeout=timeout)
        lines = p.stdout.strip().splitlines()
        try:
            out = json.loads(lines[-1]) if lines else {}
        except json.JSONDecodeError:
            out = {"_raw": p.stdout}
        return p.returncode, out, p

    def delegate(self, name, *extra, brief="Fix add() in calc.py."):
        return self.jobs("delegate", "--name", name, "--repo", self.env.repo, "--owned", "calc.py",
                         "--check", f"{PY} check_add.py", "--brief", brief, *extra)

    def dispatch(self, **extra):
        r = subprocess.run([PY, "-m", "turngreen.dispatch", "--once"], cwd=str(ROOT), env=self.e(**extra),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        return r

    def fake(self):
        f = self.env.tmp / "fake_worker.py"; f.write_text(FAKE_WORKER)
        return {"TURNGREEN_WORKER_CMD": f"{PY} {f}"}

    def model(self, script):
        self.llm = MockLLM(script); self.url = self.llm.url

    # ---- delegate ----
    def test_delegate_writes_a_dispatcher_spec(self):
        rc, out, p = self.delegate("j1", "--guard", f"{PY} guard_mul.py", "--requires", self.env.tmp / "dep",
                                   "--env", "TURNGREEN_MODEL=1", "--", "--max-turns", "5")
        self.assertEqual(rc, 0, p.stderr[-1500:])
        self.assertEqual(out["name"], "j1")
        self.assertEqual(out["state"], "waiting", "a missing --requires path holds the job")
        spec = json.loads((self.q / "j1.json").read_text())
        self.assertEqual(spec["name"], "j1")
        self.assertEqual(spec["repo"], str(self.env.repo))
        self.assertEqual(spec["requires"], [str(self.env.tmp / "dep")])
        self.assertEqual(spec["env"], {"TURNGREEN_MODEL": "1"})
        a = spec["args"]
        self.assertEqual(a[a.index("--owned") + 1], "calc.py")
        self.assertEqual(a[a.index("--check") + 1], f"{PY} check_add.py")
        self.assertEqual(a[a.index("--guard") + 1], f"{PY} guard_mul.py")
        self.assertEqual(pathlib.Path(a[a.index("--brief-file") + 1]).read_text(), "Fix add() in calc.py.")
        self.assertEqual(a[-2:], ["--max-turns", "5"])
        (self.env.tmp / "dep").write_text("")
        self.assertEqual(self.jobs("status", "j1")[1]["state"], "queued")

    def test_delegate_rejects_duplicate_and_bad_names(self):
        self.assertEqual(self.delegate("j1")[0], 0)
        rc, out, _ = self.delegate("j1")
        self.assertEqual(rc, 2); self.assertIn("error", out)
        for bad in ("../x", "a/b", "", "-x"):
            rc, out, _ = self.delegate(bad)
            self.assertEqual(rc, 2, bad); self.assertIn("error", out)
        self.assertEqual(sorted(p.name for p in self.q.glob("*.json")), ["j1.json"])
        rc, out, _ = self.jobs("delegate", "--name", "j2", "--repo", self.env.tmp, "--owned", "calc.py", "--check", "true", "--brief", "x")
        self.assertEqual(rc, 2, "repo must be a git checkout"); self.assertIn("git", out["error"])
        rc, out, _ = self.jobs("delegate", "--name", "j3", "--repo", self.env.repo, "--owned", "", "--check", "true", "--brief", "x")
        self.assertEqual(rc, 2, "owned must not be empty")

    def test_relative_repo_survives_dispatch_from_another_directory(self):
        rc, _, p = self.jobs("delegate", "--name", "relative", "--repo", os.path.relpath(self.env.repo, ROOT),
                             "--owned", "calc.py", "--check", "true", "--brief", "Check the branch.")
        self.assertEqual(rc, 0, p.stderr)
        self.assertEqual(json.loads((self.q / "relative.json").read_text())["repo"], str(self.env.repo))

    def test_startup_failure_without_a_live_log_is_terminal(self):
        self.delegate("early")
        self.dispatch(TURNGREEN_WORKER_CMD=f"{PY} -c 'raise SystemExit(2)'")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            state = self.jobs("status", "early")[1]["state"]
            if state == "lost":
                break
            time.sleep(0.1)
        self.assertEqual(state, "lost")

    def test_delegate_accepts_dependency_paths_and_rejects_invalid_owned_and_env(self):
        from turngreen import config, jobs
        cfg = config.Config(home=self.env.gh, queue_dir=self.q, branch_prefix="test/", job_env_allow=["X"])

        def queue(**opts):
            return jobs.delegate("path", self.env.repo, opts.pop("owned", "calc.py"), "true", brief="x", cfg=cfg, **opts)

        for opts in ({"owned": "../calc.py"}, {"owned": ".git/config"}, {"env": {"X": "bad\0value"}}):
            with self.assertRaises(jobs.JobError):
                queue(**opts)
        self.assertEqual(queue(requires=[self.env.tmp / "done"])["state"], "waiting")

    def test_list_and_unknown(self):
        self.delegate("a1"); self.delegate("a2")
        rc, out, _ = self.jobs("list")
        self.assertEqual(rc, 0)
        self.assertEqual(sorted((j["name"], j["state"]) for j in out["jobs"]), [("a1", "queued"), ("a2", "queued")])
        rc, out, _ = self.jobs("status", "nope")
        self.assertEqual(rc, 2); self.assertIn("error", out)

    # ---- the whole loop: delegate -> dispatcher -> real worker -> wait -> status -> diff ----
    def test_end_to_end_pass(self):
        self.env.gh.mkdir(exist_ok=True)
        (self.env.gh / "config.toml").write_text("cleanup_worktrees = true\n")
        self.model([{"calls": [FIX]}, {"calls": [FINISH]}])
        self.assertEqual(self.delegate("e1")[0], 0)
        self.dispatch()
        rc, out, p = self.jobs("wait", "e1", "--timeout", 120)
        self.assertEqual(rc, 0, p.stderr[-1500:])
        self.assertEqual((out["name"], out["state"]), ("e1", "pass"))
        rc, st, _ = self.jobs("status", "e1")
        self.assertEqual(st["state"], "pass")
        self.assertEqual(st["branch"], "turngreen/e1")
        self.assertEqual(st["summary"]["status"], "pass", "status carries the worker's end summary")
        self.assertEqual(st["summary"]["cleanup"], "removed")
        self.assertFalse(self.env.worktree("e1").exists())
        rc, d, _ = self.jobs("diff", "e1")
        self.assertEqual(rc, 0)
        self.assertIn("+    return a + b", d["diff"])
        self.assertIn("-    return a - b", d["diff"])
        git(self.env.repo, "branch", "-f", "turngreen/e1", "master")
        self.assertEqual(self.jobs("diff", "e1")[1]["diff"], d["diff"])

    def test_failed_run_diff_and_retry_after_cleanup(self):
        self.env.gh.mkdir(exist_ok=True)
        (self.env.gh / "config.toml").write_text("cleanup_worktrees = true\n")
        self.model([{"calls": [WRONG]}, {"calls": [FINISH]}])
        self.delegate("f1", "--", "--max-turns", "3")
        self.dispatch()
        rc, out, _ = self.jobs("wait", "f1", "--timeout", 120)
        self.assertEqual(out["state"], "fail")
        self.assertFalse(self.env.worktree("f1").exists())
        d = self.jobs("diff", "f1")[1]["diff"]
        self.assertIn("+    return a * b", d, "diff must show the WIP commit without a checkout")
        rc, r, p = self.jobs("retry", "f1", "--feedback", "Use + not *.")
        self.assertEqual(rc, 0, p.stderr[-1500:])
        self.assertEqual(r["name"], "f1-r2")
        spec = json.loads((self.q / "f1-r2.json").read_text())
        brief = pathlib.Path(spec["args"][spec["args"].index("--brief-file") + 1]).read_text()
        self.assertIn("Fix add() in calc.py.", brief)
        self.assertIn("Use + not *.", brief)
        self.assertEqual(spec["args"][-2:], ["--max-turns", "3"], "retry keeps the original spec")
        self.assertEqual(self.jobs("retry", "f1", "--feedback", "again")[1]["name"], "f1-r3")
        self.assertEqual(self.jobs("retry", "f1-r2", "--feedback", "x")[0], 2, "only finished jobs can be retried")

    def test_unknown_job_names_the_queue_it_searched(self):
        rc, out, _ = self.jobs("status", "nope")
        self.assertEqual(rc, 2); self.assertIn("unknown job: nope", out["error"]); self.assertIn(str(self.q), out["error"])

    def test_retry_keeps_inline_brief_and_adds_feedback(self):
        self.q.mkdir()
        spec = {"name": "inline", "repo": str(self.env.repo),
                "args": ["--owned", "calc.py", "--check", "true", "--brief", "Original goal."]}
        (self.q / "inline.json").write_text(json.dumps(spec))
        self.assertEqual(self.jobs("cancel", "inline")[0], 0)
        self.assertEqual(self.jobs("retry", "inline", "--feedback", "New guidance.")[0], 0)
        args = json.loads((self.q / "inline-r2.json").read_text())["args"]
        self.assertNotIn("--brief", args)
        text = pathlib.Path(args[args.index("--brief-file") + 1]).read_text()
        self.assertIn("Original goal.", text)
        self.assertIn("New guidance.", text)

    def test_cancel_a_hand_written_spec_the_dispatcher_launched(self):
        # the dispatcher can launch specs that someone wrote by hand into the queue. Those specs must also be cancellable.
        import signal
        (self.q / "launched").mkdir(parents=True, exist_ok=True)
        (self.q / "launched" / "hw1.json").write_text(json.dumps({"name": "hw1", "repo": str(self.env.repo),
                                                                  "args": ["--owned", "calc.py", "--check", "true", "--brief", "x"]}))
        worker = subprocess.Popen([PY, "-c", "import time; time.sleep(120)", "--repo", str(self.env.repo), "--name", "hw1"],
                                  start_new_session=True)
        try:
            live = self.env.gh / "live"; live.mkdir(parents=True, exist_ok=True)
            (live / "hw1.jsonl").write_text(json.dumps({"t": time.time(), "type": "start", "name": "hw1", "pid": worker.pid}) + "\n")
            self.assertEqual(self.jobs("status", "hw1")[1]["state"], "running")
            rc, out, p = self.jobs("cancel", "hw1")
            self.assertEqual((rc, out.get("state")), (0, "cancelled"), p.stderr[-800:])
            self.assertIsNotNone(worker.wait(10))
        finally:
            if worker.poll() is None:
                os.killpg(worker.pid, signal.SIGKILL); worker.wait()

    def test_already_passes_is_terminal(self):
        self.env.cleanup(); self.env = Env(calc=__import__("tests.harness.fixture", fromlist=["x"]).CALC_FIXED)
        self.q = self.env.tmp / "queue"
        self.model([])
        self.delegate("p1"); self.dispatch()
        rc, out, _ = self.jobs("wait", "p1", "--timeout", 60)
        self.assertEqual((rc, out["state"]), (0, "already_passes"))

    # ---- wait ----
    def test_wait_times_out_and_returns_first_finished(self):
        self.delegate("w1")
        t = time.time()
        rc, out, _ = self.jobs("wait", "w1", "--timeout", 1)
        self.assertEqual(rc, 1); self.assertTrue(out.get("timeout"))
        self.assertLess(time.time() - t, 10)
        live = self.env.gh / "live"; live.mkdir(parents=True, exist_ok=True)
        (live / "w2.jsonl").write_text(json.dumps({"type": "start", "name": "w2", "pid": 999999}) + "\n" +
                                       json.dumps({"type": "end", "name": "w2", "status": "fail"}) + "\n")
        (self.q / "launched").mkdir(parents=True, exist_ok=True)
        (self.q / "launched" / "w2.json").write_text(json.dumps({"name": "w2", "repo": str(self.env.repo), "args": []}))
        rc, out, _ = self.jobs("wait", "w1", "w2", "--timeout", 5)
        self.assertEqual((rc, out["name"], out["state"]), (0, "w2", "fail"))

    # ---- states of a launched job ----
    def test_running_lost_and_cancel(self):
        self.delegate("r1"); self.dispatch(**self.fake()); time.sleep(1.0)
        self.assertEqual(self.jobs("status", "r1")[1]["state"], "running")
        pid = json.loads((self.env.gh / "live" / "r1.jsonl").read_text().splitlines()[0])["pid"]
        rc, out, _ = self.jobs("cancel", "r1")
        self.assertEqual((rc, out["state"]), (0, "cancelled"))
        for _ in range(50):
            try:
                os.kill(pid, 0); time.sleep(0.1)
            except ProcessLookupError:
                break
        else:
            self.fail("cancel must stop the run's process group")
        self.assertEqual(self.jobs("status", "r1")[1]["state"], "cancelled")
        self.assertEqual(self.jobs("cancel", "r1")[0], 2, "cancelling a finished job is an error")
        # a run that died with no end event and no result summary is "lost"
        self.delegate("r2"); self.dispatch(**self.fake()); time.sleep(1.0)
        pid2 = json.loads((self.env.gh / "live" / "r2.jsonl").read_text().splitlines()[0])["pid"]
        os.killpg(pid2, signal.SIGKILL); time.sleep(0.5)
        self.assertEqual(self.jobs("status", "r2")[1]["state"], "lost")

    def test_cancel_queued_job_never_launches(self):
        self.delegate("c1")
        rc, out, _ = self.jobs("cancel", "c1")
        self.assertEqual((rc, out["state"]), (0, "cancelled"))
        self.assertFalse((self.q / "c1.json").exists())
        self.dispatch(**self.fake())
        self.assertFalse((self.env.gh / "live" / "c1.jsonl").exists())
        self.assertEqual(self.jobs("status", "c1")[1]["state"], "cancelled")
        rc, out, _ = self.jobs("retry", "c1", "--feedback", "Now go.")
        self.assertEqual((rc, out["name"], out["state"]), (0, "c1-r2", "queued"), "a job cancelled before launch can be retried")

    def test_cancel_during_worker_startup(self):
        probe = self.env.tmp / "early.py"
        probe.write_text("import time\ntime.sleep(1)\n" + FAKE_WORKER)
        self.delegate("early")
        self.dispatch(TURNGREEN_WORKER_CMD=f"{PY} {probe}")
        self.assertEqual(self.jobs("cancel", "early")[1]["state"], "cancelled")
        time.sleep(1.2)
        self.assertFalse((self.env.gh / "live/early.jsonl").exists(), "the worker ran after cancellation")

    def test_stderr_json_in_result_log_is_not_a_summary(self):
        self.delegate("s1"); self.dispatch(**self.fake()); time.sleep(1.0)
        (self.env.gh / "logs" / "s1.result.json").write_text('{"warning": "x"}\n')
        self.assertEqual(self.jobs("status", "s1")[1]["state"], "running")

    # ---- hint ----
    def test_hint_appends_for_the_worker(self):
        self.delegate("h1")
        self.assertEqual(self.jobs("hint", "h1", "Look at calc.py line 2.")[0], 0)
        self.assertEqual(self.jobs("hint", "h1", "Use +.")[0], 0)
        text = (self.env.gh / "hints" / "h1.md").read_text()
        self.assertIn("Look at calc.py line 2.", text); self.assertIn("Use +.", text)
        self.assertLess(text.index("line 2"), text.index("Use +"))
        self.assertEqual(self.jobs("hint", "nope", "x")[0], 2)


if __name__ == "__main__":
    unittest.main()
