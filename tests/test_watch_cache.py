"""/api/tasks must not parse every live log again on every poll.

gatehouse.watch.server.summary(p) keeps a cache for each path (module dict `_CACHE`, keyed by str(path)). On each call it decodes ONLY the complete lines added since its last call
for that path. It holds back a trailing partial line until its newline arrives. It must return exactly what a fresh full parse
returns. If a file shrank or was replaced (a rerun with the same name rewrites live/<name>.jsonl), the cache parses it again from the start.
The code still checks liveness (pid -> "stopped") and the time-dependent health flags on every call. The cache keeps only what the
summary and health.flags need (not whole tool results or deltas), so memory stays small.
"""
import importlib, json, os, pathlib, shutil, subprocess, sys, tempfile, time, unittest
from tests.harness.fixture import PY


def ev_start(name, pid, t):
    return {"t": t, "type": "start", "name": name, "repo": "/r", "owned": "a.py", "check": "c", "pid": pid, "max_turns": 9, "max_min": 9}


class Cache(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = pathlib.Path(tempfile.mkdtemp(prefix="gatehouse-cache-"))
        cls.old_env = dict(os.environ)
        os.environ["GATEHOUSE_HOME"] = str(cls.tmp / "home")
        os.environ["GATEHOUSE_ENGINE_CONTAINER"] = "no-such-container"
        sys.modules.pop("gatehouse.watch.server", None)
        cls.server = importlib.import_module("gatehouse.watch.server")

    @classmethod
    def tearDownClass(cls):
        os.environ.clear(); os.environ.update(cls.old_env)
        sys.modules.pop("gatehouse.watch.server", None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.live = self.tmp / "home" / "live"; self.live.mkdir(parents=True, exist_ok=True)
        self.decoded = 0
        real = json.loads
        test = self

        class CountingJson:
            def __getattr__(self, k):
                return getattr(json, k)

            @staticmethod
            def loads(s, *a, **k):
                test.decoded += 1
                return real(s, *a, **k)
        self._orig_json = self.server.json
        self.server.json = CountingJson()

    def tearDown(self):
        self.server.json = self._orig_json

    def write(self, name, evs, mode="w"):
        p = self.live / f"{name}.jsonl"
        with open(p, mode) as f:
            f.write("".join(json.dumps(e) + "\n" for e in evs))
        return p

    def fresh(self, p):
        """A full parse of the same content under a path that the cache has never seen."""
        q = self.live / f"fresh-{time.time_ns()}.jsonl"; shutil.copy(p, q)
        s = self.server.summary(q); q.unlink()
        s.pop("name"); s.pop("mtime")
        return s

    def same(self, p):
        s = self.server.summary(p)
        s.pop("name"); s.pop("mtime")
        self.assertEqual(s, self.fresh(p))
        return s

    def test_only_appended_lines_are_decoded(self):
        t = time.time() - 50
        evs = [ev_start("a", os.getpid(), t)] + [{"t": t + i, "type": "turn", "n": i, "elapsed_min": 0} for i in range(1, 201)]
        p = self.write("a", evs)
        self.server.summary(p)
        self.decoded = 0
        self.server.summary(p)
        self.assertEqual(self.decoded, 0, "an unchanged file must not be decoded again")
        self.write("a", [{"t": t + 300, "type": "tool", "name": "replace_in_file", "args": {}, "result": "ok: replaced"},
                         {"t": t + 301, "type": "turn", "n": 201, "elapsed_min": 1}], mode="a")
        self.decoded = 0
        s = self.server.summary(p)
        self.assertEqual(self.decoded, 2, "only the two appended lines may be decoded")
        self.assertEqual((s["turns"], s["edits"], s["status"]), (201, 1, "running"))

    def test_tool_in_progress_and_cancelled_state(self):
        now = time.time()
        p = self.write("pending", [ev_start("pending", os.getpid(), now),
                                   {"type": "tool_start", "name": "run_shell", "t": now + 1}])
        s = self.server.summary(p)
        self.assertEqual((s.get("last_type"), s.get("last_tool")), ("tool_start", "run_shell"))
        marker = self.live.parent / "cancelled" / "pending"
        marker.parent.mkdir(exist_ok=True)
        marker.touch()
        self.assertEqual(self.server.summary(p)["status"], "cancelled")

    def test_missing_pid_is_not_running(self):
        self.assertEqual(self.server.summary(self.write("empty", []))["status"], "stopped")

    def test_incremental_equals_full_parse(self):
        t = time.time() - 4 * 3600
        p = self.write("b", [ev_start("b", os.getpid(), t)])
        self.same(p)
        chunks = [
            [{"t": t + 1, "type": "turn", "n": 1, "elapsed_min": 0}, {"t": t + 2, "type": "delta", "kind": "reasoning", "text": "think "}],
            [{"t": t + 3, "type": "usage", "prompt": 10, "completion": 30, "secs": 1},
             {"t": t + 4, "type": "tool", "name": "run_check", "args": {}, "result": "FAIL: TIMED OUT"}],
            [{"t": t + 5, "type": "tool", "name": "run_check", "args": {}, "result": "FAIL regress:mul"},
             {"t": t + 6, "type": "tool", "name": "write_file", "args": {}, "result": "ok: wrote"}],
        ]
        for c in chunks:
            self.write("b", c, mode="a")
            s = self.same(p)
        self.assertEqual(s["checks"], 2); self.assertEqual(s["tokens"], 30); self.assertEqual(s["last_tool"], "write_file")
        self.assertTrue(any(f.startswith("long:") for f in s["flags"]), s["flags"])
        self.assertTrue(any(f.startswith("bad:") for f in s["flags"]), s["flags"])

    def test_partial_line_held_back(self):
        t = time.time() - 50
        p = self.write("c", [ev_start("c", os.getpid(), t)])
        self.server.summary(p)
        line = json.dumps({"t": t + 1, "type": "turn", "n": 7, "elapsed_min": 0}) + "\n"
        with open(p, "a") as f:
            f.write(line[:15])
        self.assertEqual(self.server.summary(p)["turns"], 0)
        with open(p, "a") as f:
            f.write(line[15:])
        self.assertEqual(self.server.summary(p)["turns"], 7, "the completed line must be read, not skipped")

    def test_rewritten_file_reparsed(self):
        t = time.time() - 50
        evs = [ev_start("d", os.getpid(), t)] + [{"t": t + i, "type": "turn", "n": i, "elapsed_min": 0} for i in range(1, 50)]
        p = self.write("d", evs)
        self.assertEqual(self.server.summary(p)["turns"], 49)
        self.write("d", [ev_start("d", os.getpid(), t + 100), {"t": t + 101, "type": "turn", "n": 1, "elapsed_min": 0}])
        self.assertEqual(self.server.summary(p)["turns"], 1, "a rerun rewrites the file: start over")
        self.assertEqual(self.server.summary(p)["start"], t + 100)

    def test_rerun_that_outgrows_the_old_file_is_reparsed(self):
        t = time.time() - 50
        p = self.write("h", [ev_start("h", os.getpid(), t), {"t": t + 1, "type": "turn", "n": 3, "elapsed_min": 0}])
        self.assertEqual(self.server.summary(p)["turns"], 3)
        evs = [ev_start("h", os.getpid() , t + 100)] + [{"t": t + 100 + i, "type": "turn", "n": i, "elapsed_min": 0} for i in range(1, 40)]
        with open(p, "r+") as f:          # same inode, truncated and rewritten longer than before (the worker reopens with "w")
            f.truncate(0); f.write("".join(json.dumps(e) + "\n" for e in evs))
        s = self.server.summary(p)
        self.assertEqual((s["turns"], s["start"]), (39, t + 100))

    def test_liveness_rechecked_every_call(self):
        sleeper = subprocess.Popen([PY, "-c", "import time; time.sleep(60)"])
        try:
            p = self.write("e", [ev_start("e", sleeper.pid, time.time() - 10)])
            self.assertEqual(self.server.summary(p)["status"], "running")
        finally:
            sleeper.kill(); sleeper.wait()
        self.assertEqual(self.server.summary(p)["status"], "stopped")

    def test_flags_use_current_time(self):
        t = time.time() - 179 * 60 - 55
        p = self.write("f", [ev_start("f", os.getpid(), t)])
        self.assertEqual(self.server.summary(p)["flags"], [])
        time.sleep(6)
        self.assertEqual(self.server.summary(p)["flags"], ["long: running 180 min"], "flags are evaluated at call time, not cached")

    def test_cache_does_not_hold_big_payloads(self):
        t = time.time() - 50
        big = "x" * 200_000
        evs = [ev_start("g", os.getpid(), t)] + [
            {"t": t + i, "type": "tool", "name": "read_file", "args": {"path": "a.py"}, "result": big} for i in range(1, 30)] + [
            {"t": t + 40, "type": "delta", "kind": "content", "text": big}]
        p = self.write("g", evs)
        self.server.summary(p)
        entry = self.server._CACHE[str(p)]
        held = len(json.dumps(entry, default=str))
        self.assertLess(held, 50_000, "the per-file cache must keep summaries, not tool results or deltas")


if __name__ == "__main__":
    unittest.main()
