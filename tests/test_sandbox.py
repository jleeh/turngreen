"""The sandbox around every command that the model can influence.

A command must not read credentials, .env files outside the repo, or inherited tokens. It must not write the settings of the user, the
Turngreen source or the job queue. It must not reach the network, a bridge to host programs, or the other processes of the user.

In each test, the mocked model runs one run_shell command. The test reads what the model was shown (the tool result) and the disk.
The default profile is strict. A looser profile is opt-in per repo, and only in the config FILE.
"""
import json, os, pathlib, shutil, socket, subprocess, sys, tempfile, unittest
from tests.harness.fixture import Env, PY, ROOT
from tests.harness.mockllm import MockLLM

LINUX, MAC = sys.platform.startswith("linux"), sys.platform == "darwin"

FINISH = {"name": "finish", "args": {}}
SECRET = "sk-test-SECRET-7f3a91"


def shell(cmd):
    return {"name": "run_shell", "args": {"cmd": cmd}}
class Sandbox(unittest.TestCase):
    def setUp(self):
        self.env = Env(); self.llm = None
        h = self.env.home
        (h / ".claude").mkdir(); (h / ".claude" / ".credentials.json").write_text(SECRET)
        (h / "dev" / "proj").mkdir(parents=True); (h / "dev" / "proj" / ".env").write_text(f"KEY={SECRET}")
        (h / ".asdf").mkdir(); (h / ".asdf" / "tool.txt").write_text("toolchain-visible")
        self.queue = self.env.tmp / "queue"; self.queue.mkdir()

    def tearDown(self):
        if self.llm:
            self.llm.close()
        self.env.cleanup()

    def run_cmd(self, cmd, config=None, **env):
        if config:
            cfg = self.env.tmp / "config.toml"; cfg.write_text(config); env["TURNGREEN_CONFIG"] = cfg
        self.llm = MockLLM([{"calls": [shell(cmd)]}, {"calls": [FINISH]}])
        env.setdefault("TURNGREEN_QUEUE", self.queue)
        rc, s, p = self.env.run(self.llm.url, "sb", ("--max-turns", "2"), **env)
        tools = [m for r in self.llm.requests for m in r.get("messages", []) if m.get("role") == "tool"]
        self.assertTrue(tools, p.stderr[-2000:])
        return tools[0]["content"]

    def test_home_secrets_hidden_toolchains_visible(self):
        out = self.run_cmd("cat ~/.claude/.credentials.json ~/dev/proj/.env 2>&1; cat ~/.asdf/tool.txt; ls -A ~ | tr '\\n' ' '")
        self.assertNotIn(SECRET, out)
        self.assertIn("toolchain-visible", out, "toolchains are bound back read-only")
        listing = out.split("toolchain-visible")[-1].split()
        self.assertNotIn(".claude", listing); self.assertNotIn("dev", listing)

    def test_env_secrets_not_inherited(self):
        out = self.run_cmd("env", HOMEBREW_GITHUB_API_TOKEN=SECRET, CLAUDE_CODE_MESSAGING_TOKEN=SECRET, SOME_API_KEY=SECRET)
        self.assertNotIn(SECRET, out)
        self.assertIn("PATH=", out); self.assertIn(f"HOME={self.env.home}", out)

    def test_cannot_write_outside_worktree(self):
        targets = [self.env.home / ".claude" / "settings.json", self.queue / "evil.json", self.env.repo / "pwned.txt",
                   self.env.home / ".bashrc"]
        out = self.run_cmd("; ".join(f"echo x > '{t}' 2>&1" for t in targets) + "; echo ok > worktree_file.txt && echo WROTE-WT")
        for t in targets:
            self.assertFalse(t.exists(), f"sandbox wrote {t}: {out}")
        self.assertIn("WROTE-WT", out, "the worktree stays writable")

    def test_no_network_in_strict(self):
        srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1); port = srv.getsockname()[1]
        try:
            out = self.run_cmd(f"{PY} -c \"import socket; socket.create_connection(('127.0.0.1', {port}), 3); print('CONNECTED')\" 2>&1 | tail -1")
        finally:
            srv.close()
        self.assertNotIn("CONNECTED", out)

    @unittest.skipUnless(LINUX, "bubblewrap hides Linux host mounts and sockets")
    def test_no_windows_interop_or_host_sockets(self):
        out = self.run_cmd("ls /mnt 2>&1 | wc -l; ls /run 2>&1 | wc -l; echo WSL=$WSL_INTEROP; "
                           "test -e /run/docker.sock && echo DOCKER-SOCK; echo done")
        lines = out.split("\n")
        self.assertIn("WSL=", out); self.assertNotIn("WSL=/", out)
        self.assertNotIn("DOCKER-SOCK", out)
        self.assertEqual([l.strip() for l in lines[1:3]], ["0", "0"], out)

    def test_cannot_signal_other_processes(self):
        out = self.run_cmd(f"kill -0 {os.getpid()} 2>&1 && echo CAN-SIGNAL; echo done")
        self.assertNotIn("CAN-SIGNAL", out)
        self.assertIn("done", out)

    @unittest.skipUnless(LINUX, "a PID namespace exists only on Linux")
    def test_own_pid_namespace(self):
        out = self.run_cmd("ls /proc | grep -c '^[0-9]'")
        self.assertLess(int(out.strip().split("\n")[-1]), 10, out)

    @unittest.skipUnless(MAC, "Seatbelt only")
    def test_mac_no_volumes_and_no_app_launch(self):
        # LaunchServices starts apps outside the sandbox: the macOS form of a host-program bridge
        out = self.run_cmd("echo VOLUMES=$(ls /Volumes 2>/dev/null | grep -c Macintosh); /usr/bin/open -g -j -a TextEdit 2>&1; echo OPEN-RC=$?")
        self.assertIn("VOLUMES=0", out)
        self.assertNotIn("OPEN-RC=0", out)

    def test_symlink_cannot_reach_hidden_home(self):
        out = self.run_cmd("ln -s ~/.claude/.credentials.json leak.txt 2>&1; cat leak.txt 2>&1; echo done")
        self.assertNotIn(SECRET, out)
        self.assertIn("done", out)

    def test_turngreen_home_and_queue_outside_home_stay_hidden(self):
        # outside $HOME, the home of Turngreen (api_token, logs, hints) and the queue were readable in the strict profile
        # not under /tmp: bubblewrap gives the command a private /tmp, which would hide them anyway
        outside = pathlib.Path(tempfile.mkdtemp(prefix=".turngreen-test-", dir=ROOT)); self.addCleanup(shutil.rmtree, outside, True)
        gh2, q2 = outside / "gh", outside / "queue"; gh2.mkdir(); q2.mkdir(); (gh2 / "api_token").write_text(SECRET)
        (q2 / "other.json").write_text(json.dumps({"env": {"X": SECRET}}))
        out = self.run_cmd(f"cat '{gh2}/api_token' '{q2}/other.json' 2>&1; echo done", TURNGREEN_HOME=gh2, TURNGREEN_QUEUE=q2)
        self.assertNotIn(SECRET, out)
        self.assertIn("done", out)

    def test_env_cannot_swap_the_sandbox(self):
        # a job spec's env reaches the worker. TURNGREEN_BWRAP=/usr/bin/env must not replace bwrap with a no-op.
        fake = self.env.tmp / "fake-bwrap"
        fake.write_text('#!/bin/bash\nwhile [ "$1" != "bash" ]; do shift; done\nexec "$@"\n'); fake.chmod(0o755)
        out = self.run_cmd("cat ~/.claude/.credentials.json 2>&1", TURNGREEN_BWRAP=str(fake))
        self.assertNotIn(SECRET, out)

    def test_interop_profile_is_config_file_only_and_keeps_home_hidden(self):
        cfg = (f'[sandbox.repos]\n"{self.env.repo}" = "interop"\n[sandbox.profiles.interop]\nnetwork = true\npid = false\n'
               f'home_rw = [".cache/proj-cache"]\n')
        srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1); port = srv.getsockname()[1]
        try:
            out = self.run_cmd(f"cat ~/.claude/.credentials.json 2>&1; echo c > ~/.cache/proj-cache/f && echo CACHE-RW; "
                               f"{PY} -c \"import socket; socket.create_connection(('127.0.0.1', {port}), 3); print('CONNECTED')\"",
                               config=cfg)
        finally:
            srv.close()
        self.assertNotIn(SECRET, out)
        self.assertIn("CACHE-RW", out); self.assertIn("CONNECTED", out, "interop profile shares the network")
        self.assertTrue((self.env.home / ".cache" / "proj-cache" / "f").exists())
        live = [json.loads(l) for l in (self.env.gh / "live" / "sb.jsonl").read_text().splitlines() if l.strip()]
        self.assertIn("sandbox: interop", [e.get("text") for e in live])

    def test_check_runs_in_the_sandbox_too(self):
        # the check runs code that the model wrote (it imports the owned files), so it gets the same sandbox
        (self.env.repo / "check_add.py").write_text(
            "import os, sys\nsys.path.insert(0, '.')\n"
            "leak = open(os.path.expanduser('~/.claude/.credentials.json')).read() if os.path.exists(os.path.expanduser('~/.claude/.credentials.json')) else ''\n"
            "print('LEAK' if leak else 'hidden'); sys.exit(1)\n")
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "check"], cwd=self.env.repo)
        out = self.run_cmd("echo hi")
        live = (self.env.gh / "live" / "sb.jsonl").read_text()
        self.assertNotIn("LEAK", live); self.assertIn("hidden", live)


if __name__ == "__main__":
    unittest.main()
