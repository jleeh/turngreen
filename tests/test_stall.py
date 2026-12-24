"""Stall detection: the worker flags a run that makes no progress, for the lead (<home>/stalled/<name>, a "stall" event, and a
request to the model for a diagnosis).

Progress is a passing check, or a check with numbers that the run did not show before. The same numbers again, a check that
failed before it printed numbers, and NOT RUN are no progress. A lead hint resets the clocks, clears the flag, and starts a quiet period.
"""
import unittest
from tests.harness.fixture import Env, PY, git
from tests.harness.mockllm import MockLLM

CHECK = {"name": "run_check", "args": {}}
LOOK = {"name": "read_file", "args": {"path": "calc.py"}}
CRASH = {"name": "replace_in_file", "args": {"path": "calc.py", "old": "def mul(a, b):", "new": "def mul(a, b)"}}
# a check that prints the value, so that an edit can change the numbers
CHECK_VAL = ("import sys\nsys.path.insert(0, '.')\nfrom calc import add\nv = add(2, 3)\n"
             "print('ok' if v == 5 else f'FAIL add: got {v * 1.0} target 5.0')\nsys.exit(0 if v == 5 else 1)\n")


class Stall(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.llm = None

    def tearDown(self):
        if self.llm:
            self.llm.close()
        self.env.cleanup()

    def go(self, script, name, tuning="", args=()):
        cfg = self.env.tmp / "config.toml"
        cfg.write_text("[tuning]\n" + tuning)
        self.llm = MockLLM(script)
        return self.env.run(self.llm.url, name, args, TURNGREEN_CONFIG=cfg)

    def marker(self, name):
        return self.env.gh / "stalled" / name

    def stalls(self, name):
        return [e["text"] for e in self.env.live_events(name) if e["type"] == "stall"]

    def stall_requested(self, i):
        return any("Stall:" in str(m["content"]) for m in self.llm.streamed()[i]["messages"] if m["role"] == "user")

    def test_early_failures_and_not_run_count(self):
        # one check with the baseline numbers, one that crashes before it prints numbers, then four NOT RUN: six calls, one with numbers.
        self.go([{"calls": [CHECK]}, {"calls": [CRASH, CHECK]}] + [{"calls": [CHECK]}] * 4, "s1")
        self.assertFalse(self.stall_requested(5), "no stall after 5 calls")
        self.assertTrue(self.stall_requested(6), "stall after the 6th call")
        text = self.marker("s1").read_text()
        self.assertRegex(text, r"^stalled at \d\d:\d\d:\d\d, turn 6: 6 check calls in a row without new numbers \(since the start, \d\d:\d\d\)")
        self.assertIn("last numbers: FAIL add:", text)
        self.assertEqual(len(self.stalls("s1")), 1)

    def test_turn_trigger(self):
        self.go([{"calls": [LOOK]}] * 6, "s2", "stall_checks = 0\nstall_turns = 5\n")
        self.assertFalse(self.stall_requested(4), "streamed()[i] is the request of turn i + 1")
        self.assertTrue(self.stall_requested(5))
        self.assertIn("turn 5: no new check numbers for 5 turns (since the start", self.marker("s2").read_text())

    def test_finish_counts_and_success_clears_a_stall(self):
        finish = {"name": "finish", "args": {}}
        fix = {"name": "replace_in_file", "args": {"path": "calc.py", "old": "a - b", "new": "a + b"}}
        rc, _, p = self.go([{"calls": [finish]}, {"calls": [finish]}, {"calls": [fix, finish]}],
                           "fin", "stall_checks = 2\n")
        self.assertEqual(rc, 0, p.stderr)
        self.assertTrue(self.stall_requested(2))
        self.assertFalse(self.marker("fin").exists())

    def test_final_success_clears_existing_stall(self):
        fix = {"name": "replace_in_file", "args": {"path": "calc.py", "old": "a - b", "new": "a + b"}}
        rc, _, _ = self.go([{"calls": [LOOK]}, {"calls": [fix]}], "cap", "stall_turns = 1\n", ("--max-turns", "2"))
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.stalls("cap")), 1)
        self.assertFalse(self.marker("cap").exists())

    def test_new_numbers_are_progress(self):
        (self.env.repo / "check_val.py").write_text(CHECK_VAL)
        git(self.env.repo, "add", "-A"); git(self.env.repo, "commit", "-qm", "check_val")
        move = {"name": "replace_in_file", "args": {"path": "calc.py", "old": "return a - b", "new": "return a - b + 20"}}
        self.go([{"calls": [CHECK]}, {"calls": [CHECK]}, {"calls": [move, CHECK]}] + [{"calls": [CHECK]}] * 3, "s3",
                "stall_checks = 3\n", args=("--check", f"{PY} check_val.py"))
        stalls = self.stalls("s3")
        self.assertEqual(len(stalls), 1, stalls)
        self.assertIn("turn 6: 3 check calls in a row without new numbers (since turn 3", stalls[0])
        self.assertIn("last numbers: FAIL add: 19.0 5.0", self.marker("s3").read_text())

    def test_hint_resets_clears_and_quiets(self):
        hints = self.env.gh / "hints"
        seen = {}

        def hint():
            hints.mkdir(parents=True, exist_ok=True); (hints / "s4.md").write_text("Look at the minus sign.")

        def look_marker():
            seen["after_hint"] = self.marker("s4").exists()
        script = [{"calls": [LOOK]}] * 12
        script[3] = {"calls": [LOOK], "before": hint}          # written during turn 4: the worker reads it at the start of turn 5
        script[5] = {"calls": [LOOK], "before": look_marker}   # turn 6
        self.go(script, "s4", "stall_checks = 0\nstall_turns = 3\nstall_quiet_turns = 4\n")
        events = [(e["type"], e.get("text", "")) for e in self.env.live_events("s4") if e["type"] in ("stall", "hint")]
        self.assertEqual([t for t, _ in events], ["stall", "hint", "stall"], events)
        self.assertIn("turn 3: no new check numbers for 3 turns", events[0][1])
        self.assertFalse(seen["after_hint"], "a hint clears the stall marker")
        # the hint arrives on turn 5 (the new start of the clock). The quiet period lasts until turn 9, so no flag on turn 8.
        self.assertIn("turn 9: no new check numbers for 4 turns (since turn 5", events[2][1])
        self.assertTrue(self.marker("s4").exists(), "a new stall writes the marker again")


if __name__ == "__main__":
    unittest.main()
