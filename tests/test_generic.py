"""Nothing in the framework is tied to one project.

A project declares what it needs in the config file:
  [tools.NAME]       custom tools (for example a headless renderer) that a job turns on with --tool NAME. They run in the sandbox unless sandbox = false
  lead_paths         check folders that the lead owns. They come from the default branch when a run starts from an older base
  [[shell_warnings]] project rules for run_shell (refuse the command, or add a note)
  agent              commit author and message prefix
  search_url         the web tools exist only when it is set. The url is required
"""
import json, os, pathlib, unittest
from tests.harness.fixture import Env, PY, git
from tests.harness.mockllm import MockLLM

FINISH = {"name": "finish", "args": {}}
SECRET = "sk-generic-SECRET-41c2"
TOOL_CFG = """
[tools.count_words]
description = "Count the words of a repo file."
command = ["wc", "-w", "{file}"]
[tools.count_words.params.file]
description = "repo-relative path"
kind = "path"
required = true

[tools.peek_home]
description = "sandboxed by default"
command = ["sh", "-c", "cat $HOME/.claude/.credentials.json 2>&1 || true"]

[tools.peek_home_trusted]
description = "explicitly unsandboxed"
command = ["sh", "-c", "cat $HOME/.claude/.credentials.json"]
sandbox = false

[tools.say_trusted]
description = "unsandboxed, one word"
command = ["echo", "said:", "{word}"]
sandbox = false
[tools.say_trusted.params.word]
description = "a word"
[tools.say_opts]
description = "unsandboxed, takes options"
command = ["echo", "opts:", "{args...}"]
sandbox = false
[tools.say_opts.params.args]
description = "options for the program"
options = true

[tools.flaky]
description = "exits 9"
command = ["sh", "-c", "echo wrote live files; exit 9"]
stall_marker = "livewrite"
[tools.flaky.stall_exit_codes]
9 = "wrote live project files"
"""


class Generic(unittest.TestCase):
    def setUp(self):
        self.env = Env(); self.llm = None
        (self.env.home / ".claude").mkdir(); (self.env.home / ".claude" / ".credentials.json").write_text(SECRET)

    def tearDown(self):
        if self.llm:
            self.llm.close()
        self.env.cleanup()

    def go(self, calls, name="g1", args=(), config="", url=None, **env):
        cfg = self.env.tmp / "config.toml"; cfg.write_text(config)
        self.llm = MockLLM([{"calls": [c]} for c in calls] + [{"calls": [FINISH]}])
        rc, s, p = self.env.run(self.llm.url if url is None else url, name, ("--max-turns", str(len(calls) + 1), *args),
                                GATEHOUSE_CONFIG=cfg, **env)
        return rc, s, p

    def tool_results(self):
        return [m["content"] for m in self.llm.requests[-1].get("messages", []) if m.get("role") == "tool"]   # each request holds all of them

    def tool_names(self):
        return {t["function"]["name"] for t in self.llm.streamed()[0]["tools"]}

    def test_custom_tool_from_config(self):
        rc, s, p = self.go([{"name": "count_words", "args": {"file": "calc.py"}},
                            {"name": "count_words", "args": {"file": "../../etc/passwd"}}], args=("--tool", "count_words"), config=TOOL_CFG)
        self.assertIn("count_words", self.tool_names(), p.stderr[-1500:])
        out = self.tool_results()
        self.assertRegex(out[0], r"^\s*\d+ calc\.py")
        self.assertTrue(out[1].startswith("ERROR"), out[1])

    def test_sandboxed_tool_can_keep_only_owned_edits(self):
        cfg = """
[tools.generate]
description = "generate fixture files"
command = ["sh", "-c", "echo generated > report.txt && touch extra.txt"]
"""
        self.go([{"name": "generate", "args": {}}], args=("--tool", "generate", "--owned", "report.txt"), config=cfg)
        wt = self.env.worktree("g1")
        self.assertEqual((wt / "report.txt").read_text().strip(), "generated")
        self.assertFalse((wt / "extra.txt").exists())

    def test_tool_params_cannot_leave_the_worktree_or_become_options(self):
        # a symlink in the worktree must not let a path param point out of it, and a model value such as "-o ~/.bashrc" must
        # not become an option of a program that runs with the user's rights (unless the param says options = true)
        (self.env.repo / "extra.txt").write_text("live repo words here")   # untracked: --link makes it a symlink into the repo
        rc, s, p = self.go([{"name": "list_dir", "args": {}},
                            {"name": "count_words", "args": {"file": "extra.txt"}},
                            {"name": "say_trusted", "args": {"word": "-n"}},
                            {"name": "say_trusted", "args": {"word": "hello"}},
                            {"name": "say_opts", "args": {"args": "--seed 3"}}],
                           args=("--tool", "count_words", "--tool", "say_trusted", "--tool", "say_opts", "--link", "extra.txt"),
                           config=TOOL_CFG)
        out = self.tool_results()
        self.assertTrue(out[1].startswith("ERROR"), out[1])
        self.assertTrue(out[2].startswith("ERROR"), out[2])
        self.assertIn("said: hello", out[3]); self.assertIn("opts: --seed 3", out[4])

    def test_tools_are_opt_in_per_job(self):
        self.go([], config=TOOL_CFG)
        self.assertFalse({"count_words", "peek_home", "flaky"} & self.tool_names())
        rc, s, p = self.go([], name="g2", args=("--tool", "nope"), config=TOOL_CFG)
        self.assertEqual((rc, s.get("status")), (2, "setup_error"), p.stderr[-800:])

    def test_custom_tools_are_sandboxed_unless_marked_trusted(self):
        self.go([{"name": "peek_home", "args": {}}, {"name": "peek_home_trusted", "args": {}}],
                args=("--tool", "peek_home", "--tool", "peek_home_trusted"), config=TOOL_CFG)
        out = self.tool_results()
        self.assertNotIn(SECRET, out[0]); self.assertIn(SECRET, out[1], "sandbox = false is the documented trusted escape hatch")

    def test_stall_exit_codes(self):
        self.go([{"name": "flaky", "args": {}}], args=("--tool", "flaky"), config=TOOL_CFG)
        live = self.env.live_events("g1")
        self.assertIn("flaky: wrote live project files: flagged for the lead", [e.get("text") for e in live if e["type"] == "stall"])
        self.assertTrue((self.env.gh / "stalled" / "g1-livewrite").exists(), "stall marker file named by the tool's stall_marker")

    def test_no_project_flags(self):
        rc, s, p = self.go([], args=("--no-such-flag",))
        self.assertEqual(rc, 2); self.assertIn("unrecognized arguments: --no-such-flag", p.stderr)

    def test_lead_paths_follow_the_default_branch(self):
        r = self.env.repo
        (r / "checks").mkdir(); (r / "checks" / "rule.txt").write_text("old rule\n")
        git(r, "add", "-A"); git(r, "commit", "-qm", "checks v1"); git(r, "branch", "oldbase")
        (r / "checks" / "rule.txt").write_text("new rule\n"); git(r, "commit", "-qam", "checks v2")
        git(r, "branch", "-m", "master", "main")               # not "master": the default branch is detected
        self.go([], args=("--base", "oldbase"), config='lead_paths = ["checks"]\n')
        self.assertEqual((self.env.worktree("g1") / "checks" / "rule.txt").read_text(), "new rule\n")
        self.go([], name="g3", args=("--base", "oldbase"))
        self.assertEqual((self.env.worktree("g3") / "checks" / "rule.txt").read_text(), "old rule\n", "without lead_paths: the base")

    def test_shell_warnings(self):
        cfg = ('[[shell_warnings]]\npattern = "tools/live_check"\nmessage = "use run_check"\nrefuse = true\n'
               '[[shell_warnings]]\npattern = "echo hi"\nmessage = "just saying"\n')
        self.go([{"name": "run_shell", "args": {"cmd": "python3 tools/live_check.py"}}, {"name": "run_shell", "args": {"cmd": "echo hi"}}],
                config=cfg)
        out = self.tool_results()
        self.assertEqual(out[0], "REFUSED: use run_check")
        self.assertIn("NOTE: just saying", out[1]); self.assertIn("hi", out[1])

    def test_agent_name_and_branch_prefix(self):
        fix = {"name": "replace_in_file", "args": {"path": "calc.py", "old": "return a - b", "new": "return a + b"}}
        rc, s, p = self.go([fix], config='agent = "bot"\nbranch_prefix = "bots/"\n')
        self.assertEqual(rc, 0, p.stderr[-1500:])
        self.assertEqual(git(self.env.repo, "log", "-1", "--format=%s %an", "bots/g1").stdout.strip(), "bot: g1 bot")

    def test_url_required_and_web_tools_need_search_url(self):
        rc, s, p = self.go([], url="")
        self.assertEqual((rc, s.get("status")), (2, "setup_error")); self.assertIn("url", s.get("why", ""))
        self.go([], name="g4")
        self.assertFalse({"web_search", "web_fetch"} & self.tool_names())
        self.go([], name="g5", config='search_url = "http://127.0.0.1:9"\n')
        self.assertTrue({"web_search", "web_fetch"} <= self.tool_names())


if __name__ == "__main__":
    unittest.main()
