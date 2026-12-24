"""End-to-end worker behavior, driven by a scripted mock model (tests/harness/mockllm.py) on a fixture repo.
"""
import unittest
from tests.harness.fixture import Env, CALC_FIXED, PY, git
from tests.harness.mockllm import MockLLM

FIX = {"name": "replace_in_file", "args": {"path": "calc.py", "old": "return a - b", "new": "return a + b"}}
FINISH = {"name": "finish", "args": {}}
CHECK = {"name": "run_check", "args": {}}


class WorkerE2E(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.llm = None

    def tearDown(self):
        if self.llm:
            self.llm.close()
        self.env.cleanup()

    def go(self, script, name="t1", args=(), **env):
        self.llm = MockLLM(script)
        return self.env.run(self.llm.url, name, args, **env)

    def test_common_argument_aliases_are_accepted(self):
        alias_fix = {"name": "replace_in_file", "args": {"file_path": "calc.py", "old_string": "return a - b", "new_string": "return a + b"}}
        rc, s, p = self.go([{"calls": [alias_fix]}, {"calls": [FINISH]}])
        self.assertEqual(rc, 0, p.stderr[-2000:])
        self.assertEqual(s["status"], "pass")

    def test_scratch_files_survive_other_new_files_do_not(self):
        # a look run rendered screenshots with a shell script and the guard deleted every one, so it could never view its own frames
        make = {"name": "run_shell", "args": {"cmd": "mkdir -p .scratch out && echo frame > .scratch/shot.txt && echo x > out/stray.txt"}}
        look = {"name": "run_shell", "args": {"cmd": "cat .scratch/shot.txt; ls out 2>&1"}}
        rc, s, p = self.go([{"calls": [make]}, {"calls": [look]}, {"calls": [FIX]}, {"calls": [FINISH]}])
        self.assertEqual(rc, 0, p.stderr[-2000:])
        tools = [m for m in self.llm.streamed()[2]["messages"] if m["role"] == "tool"]
        self.assertIn("frame", tools[-1]["content"], "the scratch file is still there")
        self.assertIn("No such file", tools[-1]["content"], "a new file outside scratch is still removed")
        first = tools[0]["content"]
        self.assertIn("out/stray.txt", first, "the stray file is reported as undone")
        self.assertNotIn(".scratch/shot.txt", first, "a kept scratch file is not reported as reverted")
        files = git(self.env.repo, "ls-tree", "-r", "--name-only", "turngreen/t1").stdout
        self.assertNotIn(".scratch/shot.txt", files, "scratch files are never committed")

    # ---- the happy path: edit, verified finish, commit on the run's own branch ----
    def test_pass_commits_on_own_branch(self):
        rc, s, p = self.go([{"calls": [FIX]}, {"calls": [FINISH]}])
        self.assertEqual(rc, 0, p.stderr[-2000:])
        self.assertEqual(s["status"], "pass")
        self.assertEqual(s["branch"], "turngreen/t1")
        show = git(self.env.repo, "show", "turngreen/t1:calc.py").stdout
        self.assertIn("return a + b", show)
        self.assertIn("return a - b", (self.env.repo / "calc.py").read_text(), "the caller's working tree must never change")
        types = [e["type"] for e in self.env.live_events("t1")]
        for t in ("start", "baseline", "turn", "tool", "end"):
            self.assertIn(t, types)

    def test_failed_run_commits_owned_work_as_wip(self):
        # the work of failed runs was only found uncommitted in worktrees. Now every end commits the owned files.
        wrong = {"name": "replace_in_file", "args": {"path": "calc.py", "old": "return a - b", "new": "return a * b"}}
        rc, s, p = self.go([{"calls": [wrong]}, {"calls": [FINISH]}], name="w1", args=("--max-turns", "2"))
        self.assertEqual((rc, s["status"]), (1, "fail"), p.stderr[-2000:])
        self.assertEqual(git(self.env.repo, "log", "-1", "--format=%s", "turngreen/w1").stdout.strip(), "turngreen WIP (fail): w1")
        self.assertIn("return a * b", git(self.env.repo, "show", "turngreen/w1:calc.py").stdout)
        self.assertIn("return a - b", (self.env.repo / "calc.py").read_text())

    def test_owned_folder_never_created_does_not_block_the_commit(self):
        # A missing optional directory must not prevent Git from staging calc.py.
        rc, s, p = self.go([{"calls": [FIX]}, {"calls": [FINISH]}], name="o1", args=("--owned", "calc.py,newdir/"))
        self.assertEqual((rc, s["status"]), (0, "pass"), p.stderr[-2000:])
        self.assertIn("return a + b", git(self.env.repo, "show", "turngreen/o1:calc.py").stdout, "the pass was not committed")
        self.assertNotIn("commit_error", s)

    def test_owned_entry_naming_a_folder_owns_it_without_the_slash(self):
        # `--owned tests` (no trailing slash) must not mean a FILE named tests, or every edit to a test file is rejected
        (self.env.repo / "notes").mkdir(); (self.env.repo / "notes" / "a.txt").write_text("old\n")
        git(self.env.repo, "add", "-A"); git(self.env.repo, "commit", "-qm", "notes")
        edit = {"name": "write_file", "args": {"path": "notes/a.txt", "content": "new\n"}}
        rc, s, p = self.go([{"calls": [edit]}, {"calls": [FIX]}, {"calls": [FINISH]}], name="d1", args=("--owned", "calc.py,notes"))
        self.assertEqual((rc, s["status"]), (0, "pass"), p.stderr[-2000:])
        self.assertEqual(git(self.env.repo, "show", "turngreen/d1:notes/a.txt").stdout, "new\n", "the folder entry did not own its file")

    # ---- gate 1: the check must fail before any work starts ----
    def test_already_passing_check_exits_3(self):
        self.env.cleanup(); self.env = Env(calc=CALC_FIXED)
        rc, s, _ = self.go([{"calls": [FINISH]}], name="t2")
        self.assertEqual(rc, 3)
        self.assertEqual(s["status"], "already_passes")
        self.assertEqual(len(self.llm.streamed()), 0, "no model call when there is nothing to do")

    # ---- gate 2: only owned files can be edited ----
    def test_edit_outside_owned_is_rejected(self):
        rc, s, _ = self.go([{"calls": [{"name": "write_file", "args": {"path": "check_add.py", "content": "print('ok')\n"}}]},
                            {"calls": [FINISH]}], name="t3")
        self.assertEqual(rc, 1)
        self.assertEqual(s["status"], "fail")
        self.assertGreaterEqual(s["edit_errors"], 1)
        self.assertNotIn("print('ok')", (self.env.worktree("t3") / "check_add.py").read_text())

    def test_shell_changes_to_owned_files_persist(self):
        # Generators can use shell commands to create owned files.
        sh = {"name": "run_shell", "args": {"cmd": "sed -i.bak 's/a - b/a + b/' calc.py && rm calc.py.bak && echo '# x' >> check_add.py && echo done"}}
        rc, s, p = self.go([{"calls": [sh]}, {"calls": [FINISH]}], name="t3b")
        self.assertEqual(rc, 0, p.stderr[-2000:])
        self.assertIn("return a + b", git(self.env.repo, "show", "turngreen/t3b:calc.py").stdout)
        self.assertNotIn("# x", git(self.env.repo, "show", "turngreen/t3b:check_add.py").stdout, "unowned changes are still undone")

    def test_finish_is_verified_not_trusted(self):
        rc, s, _ = self.go([{"calls": [FINISH]}], name="t4")
        self.assertEqual(rc, 1)
        tool_msgs = [m for m in self.llm.requests[1]["messages"] if m["role"] == "tool"]
        self.assertTrue(tool_msgs[-1]["content"].startswith("Not done"), tool_msgs[-1]["content"][:200])

    def test_verified_finish_stops_the_batch(self):
        later = {"name": "write_file", "args": {"path": "calc.py", "content": "unchecked\n"}}
        rc, s, p = self.go([{"calls": [FIX, FINISH, later]}])
        self.assertEqual(rc, 0, p.stderr[-2000:])
        self.assertEqual(git(self.env.repo, "show", "turngreen/t1:calc.py").stdout, CALC_FIXED)
        self.assertNotIn("write_file", s["tool_counts"])

    def test_non_object_tool_arguments_do_not_crash_worker(self):
        bad = {"name": "read_file", "args": ["calc.py"]}
        rc, s, p = self.go([{"calls": [bad]}, {"calls": [FIX, FINISH]}])
        self.assertEqual(rc, 0, p.stderr[-2000:])
        result = next(e["result"] for e in self.env.live_events("t1") if e["type"] == "tool")
        self.assertIn("bad arguments", result)

    def test_commit_failure_cannot_publish_a_pass(self):
        git(self.env.repo, "config", "commit.gpgsign", "true")
        git(self.env.repo, "config", "gpg.program", "false")
        rc, s, p = self.go([{"calls": [FIX, FINISH]}])
        self.assertEqual((rc, s["status"]), (1, "fail"), p.stderr[-2000:])
        self.assertTrue(s["commit_error"])
        self.assertEqual((self.env.worktree("t1") / "calc.py").read_text(), CALC_FIXED)

    def test_scratch_in_owned_folder_is_not_staged(self):
        self.env.gh.mkdir()
        (self.env.gh / "config.toml").write_text('scratch = ["out/tmp"]\n')
        make = {"name": "run_shell", "args": {"cmd": "mkdir -p out/tmp && echo frame > out/tmp/shot && echo asset > out/asset"}}
        rc, s, p = self.go([{"calls": [make, FIX, FINISH]}], args=("--owned", "calc.py,out/"))
        self.assertEqual(rc, 0, p.stderr[-2000:])
        files = git(self.env.repo, "ls-tree", "-r", "--name-only", s["branch"]).stdout.splitlines()
        self.assertIn("out/asset", files)
        self.assertNotIn("out/tmp/shot", files)

    def test_tracked_file_inside_scratch_is_not_a_disposable_output(self):
        self.env.gh.mkdir()
        (self.env.gh / "config.toml").write_text('scratch = ["out/tmp"]\n')
        target = self.env.repo / "out/tmp/tracked"
        target.parent.mkdir(parents=True)
        target.write_text("original")
        git(self.env.repo, "add", "out")
        git(self.env.repo, "commit", "-qm", "tracked fixture")
        make = {"name": "run_shell", "args": {"cmd": "echo changed > out/tmp/tracked"}}
        rc, _, p = self.go([{"calls": [make, FIX, FINISH]}], args=("--owned", "calc.py,out/"))
        self.assertEqual(rc, 0, p.stderr[-2000:])
        self.assertEqual((self.env.worktree("t1") / "out/tmp/tracked").read_text(), "original")

    # ---- gate 3: guards are recorded on the base, and a newly failing guard fails the run ----
    def test_guard_break_fails_run(self):
        breaks_mul = {"name": "write_file", "args": {"path": "calc.py",
                      "content": "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a + b\n"}}
        rc, s, _ = self.go([{"calls": [breaks_mul]}, {"calls": [FINISH]}], name="t5", args=["--guard", f"{PY} guard_mul.py"])
        self.assertEqual(rc, 1)
        self.assertEqual(s["guard_base"], {f"{PY} guard_mul.py": [0, []]})
        finish_result = [m for m in self.llm.requests[2]["messages"] if m["role"] == "tool"][-1]["content"]
        self.assertIn("BREAKS other code", finish_result)
        self.assertIn("mul", finish_result)

    def test_guard_clean_passes(self):
        rc, s, _ = self.go([{"calls": [FIX]}, {"calls": [FINISH]}], name="t6", args=["--guard", f"{PY} guard_mul.py"])
        self.assertEqual(rc, 0)
        self.assertEqual(s["status"], "pass")

    def test_guard_new_failure_name_caught_when_exit_code_unchanged(self):
        breaks_mul = {"name": "write_file", "args": {"path": "calc.py",
                      "content": "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a + b\n"}}
        rc, s, _ = self.go([{"calls": [breaks_mul]}, {"calls": [FINISH]}], name="t5b", args=["--guard", f"{PY} guard_pre.py"])
        self.assertEqual(rc, 1)
        self.assertEqual(s["guard_base"], {f"{PY} guard_pre.py": [1, ["pre:"]]})  # names keep the trailing colon (FAILNAME regex)
        finish_result = [m for m in self.llm.requests[2]["messages"] if m["role"] == "tool"][-1]["content"]
        self.assertIn("newly failing ['mul:']", finish_result)

    def test_guard_preexisting_failure_tolerated(self):
        rc, s, _ = self.go([{"calls": [FIX]}, {"calls": [FINISH]}], name="t5c", args=["--guard", f"{PY} guard_pre.py"])
        self.assertEqual(rc, 0)
        self.assertEqual(s["status"], "pass")

    # ---- gate 4: required exports (the run passes the check but skips the feature) ----
    def test_missing_required_export_blocks_pass(self):
        rc, s, _ = self.go([{"calls": [FIX]}, {"calls": [FINISH]}], name="t7", args=["--require-exports", "calc.py:add,sub"])
        self.assertEqual(rc, 1)
        self.assertEqual(s["missing_exports"], ["calc.py:sub"])

    # ---- gate 5: a run that is cut off with crashing code hands back the last state that ran ----
    def test_crash_restores_last_running_state(self):
        harmless = {"name": "replace_in_file", "args": {"path": "calc.py", "old": "return a - b", "new": "return a - b  # step"}}
        crash = {"name": "replace_in_file", "args": {"path": "calc.py", "old": "def mul(a, b):", "new": "def mul(a, b)"}}
        rc, s, _ = self.go([{"calls": [harmless]}, {"calls": [CHECK]}, {"calls": [crash]}], name="t8")
        self.assertEqual(rc, 1)
        self.assertEqual(s.get("restored_from_turn"), 2)
        self.assertIn("return a - b  # step", (self.env.worktree("t8") / "calc.py").read_text())
        self.assertIn("def mul(a, b):", (self.env.worktree("t8") / "calc.py").read_text())

    # ---- steering: a lead note written before launch reaches the model on turn 1 ----
    def test_lead_hint_delivered(self):
        (self.env.gh / "hints").mkdir(parents=True, exist_ok=True)
        (self.env.gh / "hints" / "t9.md").write_text("Use the plus operator.")
        self.go([{"calls": [FIX]}, {"calls": [FINISH]}], name="t9")
        first = self.llm.streamed()[0]["messages"]
        self.assertTrue(any("Note from the lead" in str(m["content"]) and "plus operator" in str(m["content"]) for m in first))

    # ---- model profile: edit pressure (a nudge after 8 turns with no edits, and the exploring tools lock after 14) ----
    def test_edit_pressure_thresholds(self):
        look = {"name": "read_file", "args": {"path": "calc.py"}}
        self.go([{"calls": [look]}] * 15, name="t10")
        st = self.llm.streamed()
        self.assertIn("8 turns without an edit", self.llm.last_user_text(self.llm.requests.index(st[8])))
        self.assertNotIn("8 turns without an edit", self.llm.last_user_text(self.llm.requests.index(st[7])))
        self.assertIn("list_dir", [t["function"]["name"] for t in st[13]["tools"]])
        self.assertNotIn("list_dir", [t["function"]["name"] for t in st[14]["tools"]])

    def test_nudges_are_counted_and_zero_compaction_keep_is_safe(self):
        self.env.gh.mkdir()
        (self.env.gh / "config.toml").write_text("[tuning]\nnudge_at = [1]\ncompact_at = 1\ncompact_keep = 0\n")
        look = {"name": "read_file", "args": {"path": "calc.py"}}
        rc, s, p = self.go([{"calls": [look]}, {"calls": [FIX, FINISH]}])
        self.assertEqual(rc, 0, p.stderr[-2000:])
        self.assertEqual(s["nudges"], 1)

    def test_run_check_not_rerun_without_change(self):
        self.go([{"calls": [CHECK]}], name="t11")
        tool_msgs = [m for m in self.llm.requests[1]["messages"] if m["role"] == "tool"]
        # the initial (pre-work) check does not count as a run, so the first run_check really runs
        self.assertTrue(tool_msgs[-1]["content"].startswith("FAIL"), tool_msgs[-1]["content"][:120])
class WorkerConfig(unittest.TestCase):
    def setUp(self):
        self.env = Env(); self.llm = MockLLM([{"calls": [FIX]}, {"calls": [FINISH]}])

    def tearDown(self):
        self.llm.close(); self.env.cleanup()

    def test_branch_prefix_and_model_name_from_config(self):
        rc, s, p = self.env.run(self.llm.url, "c1", TURNGREEN_BRANCH_PREFIX="gh/", TURNGREEN_MODEL="qwen-test")
        self.assertEqual(rc, 0, p.stderr[-2000:])
        self.assertEqual(s["branch"], "gh/c1")
        self.assertIn("return a + b", git(self.env.repo, "show", "gh/c1:calc.py").stdout)
        self.assertEqual(self.llm.streamed()[0]["model"], "qwen-test")

    def test_home_from_config(self):
        other = self.env.tmp / "elsewhere"
        rc, s, _ = self.env.run(self.llm.url, "c2", TURNGREEN_HOME=other)
        self.assertEqual(rc, 0)
        self.assertTrue((other / "live" / "c2.jsonl").exists())
        self.assertTrue((other / "wt" / "c2").exists())


if __name__ == "__main__":
    unittest.main()
