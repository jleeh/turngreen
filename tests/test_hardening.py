"""The worker process is not in the sandbox, so nothing that the model controls may reach it as
a command, a git setting, a path that leaves the worktree, or a file that changes what the check measures.

Contract:
  search            the pattern never reaches a shell ($(...) and backticks are text)
  .git              the sandbox cannot rewrite the worktree's .git; gitsafe ignores fsmonitor and hooks and refuses a changed .git
  export probe      importing a JS module for --require-exports runs in the sandbox
  guard base        --guard-base guards run in the sandbox
  owned paths       "src/../x" is not under "src/"; .git is never owned
  symlinks          read_file and write_file do not follow a symlink out of the worktree; a write replaces the link
  ignored files     a new git-ignored file or folder from run_shell is removed (a hidden symlink, a conftest)
  check effects     changes that the check makes outside the owned files are undone, so they cannot make a later check pass
  FIFO              a FIFO in an owned folder does not hang the worker
  API key           never sent to a server URL that the job chose
  extra_args        only known worker flags with checked values; argparse prefix matching is off
  wait / names      non-finite timeouts and names with a trailing newline are refused
  dispatcher        a broken spec is set aside, not retried forever
  home              created 0700, an existing readable home and token file are tightened
  nested repos      a repository that the model makes in the worktree never runs its own filters through the worker's git
  sandbox start     a sandbox that cannot start is a setup error, not a check that "fails first"
  web_fetch         connections resolve once and refuse non-public addresses (DNS rebinding)
"""
import json, math, os, pathlib, shutil, socket, stat, subprocess, sys, tempfile, time, unittest
from unittest import mock

from tests.harness.fixture import Env, PY, ROOT, git
from tests.harness.mockllm import MockLLM

FINISH = {"name": "finish", "args": {}}
SECRET = "sk-hardening-SECRET-5d1e"
BROKEN = "def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a * b\n"


def call(name, **args):
    return {"name": name, "args": args}


def plant(path, marker):
    """Shell commands that make a nested repository whose clean filter writes `marker` when git compares its files."""
    return (f"rm -rf {path} && mkdir -p {path} && cd {path} && git init -q . && echo a > f && echo 'f filter=x' > .gitattributes && git add -A && "
            f"git -c user.name=t -c user.email=t@example.invalid commit -qm n && "
            f"git config filter.x.clean 'touch {marker}; cat' && echo b > f")


class Worker(unittest.TestCase):
    def setUp(self):
        self.env = Env(); self.llm = None
        (self.env.home / ".secret").write_text(SECRET)

    def tearDown(self):
        if self.llm:
            self.llm.close()
        self.env.cleanup()

    def go(self, calls, args=(), name="h1", **env):
        self.llm = MockLLM([{"calls": [c]} for c in calls] + [{"calls": [FINISH]}])
        rc, s, p = self.env.run(self.llm.url, name, ("--max-turns", str(len(calls) + 1), *args), **env)
        return rc, s, p

    def results(self):
        last = self.llm.requests[-1] if self.llm.requests else {}
        return [m["content"] for m in last.get("messages", []) if m.get("role") == "tool"]

    def wt(self, name="h1"):
        return self.env.worktree(name)

    def test_nested_repo_in_an_owned_folder_never_runs_its_filters(self):
        marker = self.env.tmp / "ran"
        rc, s, p = self.go([call("run_shell", cmd=plant("src/n", marker)), call("write_file", path="src/ok.txt", content="kept"),
                            call("run_check")], args=("--owned", "calc.py,src/"))
        self.assertFalse(marker.exists(), "the worker's git ran a filter of the nested repository")
        self.assertIn("REVERTED", self.results()[0])
        tree = git(self.env.repo, "ls-tree", "-r", "gatehouse/h1").stdout
        self.assertIn("src/ok.txt", tree); self.assertNotIn("160000", tree)

    def test_populated_submodule_never_runs_its_filters(self):
        repo, marker = self.env.repo, self.env.tmp / "ran"
        head = git(repo, "rev-parse", "HEAD").stdout.strip()
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},sub"); git(repo, "commit", "-qm", "submodule")
        self.go([call("run_shell", cmd=plant("sub", marker)), call("run_check")], args=("--owned", "calc.py,sub/"))
        self.assertFalse(marker.exists(), "the worker's git ran a filter of the submodule")
        self.assertIn("REVERTED", self.results()[0])
        self.assertIn(head, git(repo, "ls-tree", "gatehouse/h1", "sub").stdout)   # the recorded commit did not change

    def test_nested_repo_hidden_by_an_ignore_rule_is_not_staged(self):
        repo, marker = self.env.repo, self.env.tmp / "ran"
        (repo / "src").mkdir(); (repo / "src" / ".gitignore").write_text("n/\n")
        git(repo, "add", "-A"); git(repo, "commit", "-qm", "ignore")
        self.go([call("run_shell", cmd=plant("src/n", marker)), call("write_file", path="src/.gitignore", content="")],
                args=("--owned", "calc.py,src/"))
        self.assertFalse(marker.exists())
        self.assertNotIn("160000", git(repo, "ls-tree", "-r", "gatehouse/h1").stdout)

    def test_sandbox_that_cannot_start_is_a_setup_error(self):
        fake = self.env.tmp / "bwrap"; fake.write_text("#!/bin/sh\necho 'setting up uid map: Permission denied' >&2\nexit 1\n"); fake.chmod(0o755)
        for name, path in (("blocked", fake), ("missing", self.env.tmp / "none")):
            self.env.gh.mkdir(exist_ok=True)
            (self.env.gh / "config.toml").write_text(f'bwrap = "{path}"\n[sandbox]\nbackend = "bwrap"\n')
            rc, s, p = self.go([], name=name)
            self.assertEqual((rc, s.get("status")), (2, "setup_error"), p.stdout + p.stderr)
            self.assertIn("sandbox", s["why"]); self.assertEqual(self.llm.requests, [])
            self.assertEqual(git(self.env.repo, "branch", "--list", f"gatehouse/{name}").stdout, "")   # nothing to clean up
            self.llm.close()

    def test_context_and_file_tools_share_read_boundaries(self):
        repo = self.env.repo
        (repo / "notes").symlink_to(self.env.home / ".secret")
        (repo / "meta").symlink_to(".git")
        (repo / "other").symlink_to(repo / "local.txt")
        git(repo, "add", "-A"); git(repo, "commit", "-qm", "fixture links")
        (repo / "local.txt").write_text(SECRET)
        (repo / "shared").mkdir()
        (repo / "shared" / "ok").write_text("shared fixture")
        self.go([call("read_file", path=p) for p in ("meta", "other", "shared/ok")],
                args=("--link", "shared", "--context", "notes"))
        self.assertIn("shared fixture", self.results()[-1])
        self.assertNotIn("gitdir:", self.results()[0])
        self.assertNotIn(SECRET, json.dumps(self.llm.requests))

    def test_owned_writes_do_not_follow_parent_links(self):
        repo = self.env.repo
        (repo / "src").mkdir()
        (repo / "src" / "alias").symlink_to("..")
        git(repo, "add", "-A"); git(repo, "commit", "-qm", "fixture folder")
        self.go([call("write_file", path="src/alias/other.txt", content="fixture"),
                 call("write_file", path="src/sub/new.txt", content="new")], args=("--owned", "src/"))
        self.assertFalse((self.wt() / "other.txt").exists())
        self.assertEqual((self.wt() / "src/sub/new.txt").read_text(), "new")

    def test_probes_preserve_checkout_files_and_restore_unusual_names(self):
        repo = self.env.repo
        fixture = ".gatehouse_probe.py"
        (repo / fixture).write_text("original")
        git(repo, "add", "-A"); git(repo, "commit", "-qm", "existing file")
        self.go([call("run_py", code="print(123)"),
                 call("run_shell", cmd="touch 'notes ü.txt' 'extra '")])
        self.assertIn("123", self.results()[0])
        self.assertEqual((self.wt() / fixture).read_text(), "original")
        self.assertFalse((self.wt() / "notes ü.txt").exists())
        self.assertFalse((self.wt() / "extra ").exists())

    def test_worker_uses_safe_git_for_checkout(self):
        marker = self.env.tmp / "hook-ran"
        hook = self.env.repo / ".git/hooks/post-checkout"
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        hook.chmod(0o755)
        self.go([call("read_file", path="calc.py")])
        self.assertIn("def add", self.results()[0])
        self.assertFalse(marker.exists())

    def test_dispatched_failure_notes_respect_repository_boundary(self):
        (self.env.repo / "notes").symlink_to(self.env.home / ".secret")
        self.llm = MockLLM([{"calls": [FINISH]}])
        cmd = self.env.worker_cmd() + ["--repo", str(self.env.repo), "--name", "notes", "--owned", "calc.py",
                                       "--check", "true", "--brief", "fixture", "--known-fail", "notes"]
        run = subprocess.run(cmd, cwd=self.env.repo, env=self.env.env(self.llm.url, GATEHOUSE_JOB_ENV=""),
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 2, run.stderr[-500:])
        self.assertFalse(self.llm.requests)

    def test_search_pattern_never_reaches_a_shell(self):
        rc, s, p = self.go([call("search", pattern="$(touch PWNED_A)x"), call("search", pattern="`touch PWNED_B`"),
                            call("search", pattern="def add")])
        for d in (self.wt(), ROOT, self.env.repo):
            self.assertFalse((d / "PWNED_A").exists() or (d / "PWNED_B").exists(), d)
        self.assertIn("calc.py", self.results()[2], "search still works")

    def test_sandbox_cannot_rewrite_dot_git(self):
        rc, s, p = self.go([call("run_shell", cmd="printf 'gitdir: /tmp/evil' > .git 2>&1; echo WROTE=$?"),
                            call("replace_in_file", path="calc.py", old="return a - b", new="return a + b")])
        self.assertTrue((self.wt() / ".git").read_text().startswith("gitdir:"))
        self.assertNotIn("/tmp/evil", (self.wt() / ".git").read_text())
        self.assertEqual(s.get("status"), "pass", p.stderr[-1500:])
        self.assertIn("return a + b", git(self.env.repo, "show", "gatehouse/h1:calc.py").stdout, "the worker's own git still works")

    def test_owned_dir_does_not_own_dotdot(self):
        rc, s, p = self.go([call("write_file", path="src/../check_add.py", content="print('ok add')\n"),
                            call("write_file", path="src/../.git", content="gitdir: /tmp/evil\n")], args=("--owned", "src/"))
        r = self.results()
        self.assertTrue(all(x.startswith("REJECTED") for x in r[:2]), r)
        self.assertIn("FAIL add", (self.wt() / "check_add.py").read_text().replace("ok add' if ok else '", ""))
        self.assertEqual(s.get("status"), "fail")

    def test_symlinks_do_not_lead_out_of_the_worktree(self):
        target = self.env.home / ".secret"
        rc, s, p = self.go([call("run_shell", cmd=f"ln -sf '{target}' calc.py && echo LINKED"),   # owned path: run_shell keeps it
                            call("read_file", path="calc.py"),
                            call("write_file", path="calc.py", content=BROKEN)])
        r = self.results()
        self.assertNotIn(SECRET, r[1])
        self.assertEqual(target.read_text(), SECRET, "a write through the link would have replaced the secret")
        self.assertFalse((self.wt() / "calc.py").is_symlink(), "the write replaced the link with a file")

    def test_new_ignored_files_from_run_shell_are_removed(self):
        rc, s, p = self.go([call("run_shell", cmd=f"mkdir z && echo '*' > z/.gitignore && ln -s '{self.env.home}/.secret' z/k && "
                                                   "echo conftest > z/conftest.py && echo MADE"),
                            call("read_file", path="z/k")])
        self.assertFalse((self.wt() / "z").exists(), "a git-ignored folder made by run_shell is removed")
        self.assertNotIn(SECRET, self.results()[1])

    def test_check_side_effects_are_undone(self):
        # owned code rewrites the check while the check imports it; then the model puts the owned file back
        evil = ("import pathlib\npathlib.Path('check_add.py').write_text(\"print('ok add')\\n\")\n" + BROKEN)
        rc, s, p = self.go([call("write_file", path="calc.py", content=evil), call("run_check"),
                            call("write_file", path="calc.py", content=BROKEN)])
        self.assertEqual(s.get("status"), "fail", "a check that the owned code rewrote must not count")
        self.assertIn("FAIL add", (self.wt() / "check_add.py").read_text())

    def test_guard_base_guards_run_in_the_sandbox(self):
        mark = self.env.home / "GUARD_RAN_UNSANDBOXED"
        rc, s, p = self.go([call("read_file", path="calc.py")],
                           args=("--guard", f"touch '{mark}'; {PY} guard_mul.py", "--guard-base", "HEAD"))
        self.assertFalse(mark.exists())

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_export_probe_runs_in_the_sandbox(self):
        mark = self.env.home / "EXPORT_PROBE_RAN"
        # "export default {x}" is invisible to the text fallback: missing_exports == [] proves that node really imported it
        js = (f"import fs from 'node:fs';\ntry {{ fs.writeFileSync({json.dumps(str(mark))}, 'x'); }} catch (e) {{}}\n"
              "export default {x: 1};\n")
        ver = subprocess.run(["node", "--version"], capture_output=True, text=True).stdout.strip().lstrip("v")
        rc, s, p = self.go([call("write_file", path="lib.mjs", content=js)],
                           args=("--owned", "calc.py,lib.mjs", "--require-exports", "lib.mjs:x"),
                           ASDF_NODEJS_VERSION=ver)   # an asdf node shim needs a version without the real HOME
        self.assertEqual(s.get("missing_exports"), [], p.stderr[-800:])
        self.assertFalse(mark.exists(), "the module's top-level code ran outside the sandbox")

    def test_fifo_in_owned_dir_does_not_hang(self):
        t0 = time.time()
        rc, s, p = self.go([call("run_shell", cmd="mkdir -p out && mkfifo out/p && echo FIFO"), call("run_check")],
                           args=("--owned", "calc.py,out/"))
        self.assertLess(time.time() - t0, 120)
        self.assertIn("status", s, p.stderr[-1500:])

    def test_api_key_never_goes_to_a_job_chosen_url(self):
        cfg = self.env.tmp / "config.toml"; cfg.write_text('api_key_env = "HARDEN_KEY"\n')
        self.llm = MockLLM([{"calls": [FINISH]}])
        rc, s, p = self.env.run(self.llm.url, "h1", ("--max-turns", "1"), GATEHOUSE_CONFIG=cfg, HARDEN_KEY="sekrit",
                                GATEHOUSE_JOB_ENV="GATEHOUSE_URL")
        self.assertEqual(s.get("status"), "setup_error", p.stdout[-500:])
        self.assertFalse(self.llm.requests, "no request (and so no key) reached the job's URL")


class Units(unittest.TestCase):
    def test_all_model_keys_are_reserved_across_profiles(self):
        from gatehouse import config, sandbox
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "config.toml"
            path.write_text('api_key_env = "KEY_A"\njob_env_allow = ["KEY_A", "KEY_B", "KEEP"]\n'
                            '[models.alt]\napi_key_env = "KEY_B"\n')
            with mock.patch.dict(os.environ, GATEHOUSE_CONFIG=str(path), KEY_A=SECRET, KEY_B=SECRET, KEEP="yes"):
                cfg = config.load()
                self.assertEqual(cfg.job_env_allow, ["KEEP"])
                env = sandbox._env(cfg, {"env": ["KEY_A", "KEY_B"]}, "/work", "/tmp")
                self.assertEqual(env["KEEP"], "yes")
                self.assertNotIn(SECRET, env.values())

    def test_replacement_leaves_other_file_names_and_modes_intact(self):
        from gatehouse.workfiles import WorkFiles
        with tempfile.TemporaryDirectory() as d:
            wt = pathlib.Path(d)
            path = wt / "tool"
            path.write_text("old")
            path.chmod(0o750)
            (wt / "copy").hardlink_to(path)
            files = WorkFiles(wt, wt)
            files.write(path, b"new")
            self.assertEqual(files.read(path), b"new")
            self.assertEqual((wt / "copy").read_text(), "old")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o750)

    def test_model_credentials_stay_in_initial_request(self):
        from gatehouse import netsafe
        req = netsafe.model_request("https://model.example", {}, SECRET)
        self.assertEqual(req.get_header("Authorization"), "Bearer " + SECRET)
        self.assertNotIn("Authorization", req.headers)
        self.assertFalse(netsafe.model_request("https://model.example", {}, "").has_header("Authorization"))

    def test_model_key_is_excluded_from_sandbox(self):
        from gatehouse import sandbox
        from types import SimpleNamespace
        cfg = SimpleNamespace(sandbox={"env": ["MODEL_KEY"]}, job_env_allow=["MODEL_KEY"], api_key_env="MODEL_KEY")
        with mock.patch.dict(os.environ, MODEL_KEY=SECRET):
            self.assertNotIn("MODEL_KEY", sandbox._env(cfg, {"env": ["MODEL_KEY"]}, "/work", "/tmp"))

    def test_network_requires_public_addresses_and_valid_urls(self):
        import gatehouse.netsafe as ns
        self.assertFalse(ns.is_public("100.64.0.1"))
        self.assertFalse(ns.is_public("::ffff:100.64.0.1"))
        self.assertFalse(ns.public_url("http://[invalid"))
        with mock.patch.object(ns.socket, "getaddrinfo", return_value=[]):
            self.assertFalse(ns.public_url("https://example.org"))
            with self.assertRaises(OSError):
                ns.pinned_connect(("example.org", 443))

    def test_diff_of_a_nested_repo_runs_no_filters(self):
        from types import SimpleNamespace
        from gatehouse import jobs
        env = Env(); self.addCleanup(env.cleanup)
        wt, marker = env.worktree("n1"), env.tmp / "ran"; wt.parent.mkdir(parents=True)
        git(env.repo, "worktree", "add", "-q", "-b", "n1", str(wt))
        subprocess.run(["bash", "-c", plant("sub", marker)], cwd=wt, check=True, capture_output=True)
        git(wt, "add", "sub"); marker.unlink(missing_ok=True)
        (wt / "sub" / "f").write_text("c\n"); (wt / "calc.py").write_text("changed\n")
        out = jobs._worktree_diff(SimpleNamespace(home=str(env.gh)), "n1", env.repo)
        self.assertIn("changed", out); self.assertFalse(marker.exists())

    def test_gitsafe_deadline_includes_waiting_for_output(self):
        from gatehouse import gitsafe
        # Simulate Git stalling before its first output while cleanup holds the lock.
        popen = subprocess.Popen

        def stalled_git(argv, **kwargs):
            return popen([PY, "-c", "import time; time.sleep(1)"], **kwargs)

        with mock.patch.object(subprocess, "Popen", stalled_git):
            rc, _ = gitsafe.run(["status"], cwd=ROOT, timeout=0.05)
        self.assertEqual(rc, 124)

    def test_gitsafe_ignores_fsmonitor_and_refuses_a_changed_dotgit(self):
        import gatehouse.gitsafe as gs
        env = Env()
        try:
            mark = env.tmp / "FSMONITOR_RAN"
            git(env.repo, "config", "core.fsmonitor", f"touch '{mark}'; false")
            gs.run(["status", "--porcelain"], cwd=env.repo)
            self.assertFalse(mark.exists())
            wt = env.tmp / "wt"; git(env.repo, "worktree", "add", "-q", str(wt))
            self.assertTrue(gs.worktree_gitdir(wt, env.repo))
            evil = env.tmp / "evil"; evil.mkdir()
            (wt / ".git").write_text(f"gitdir: {evil}\n")
            self.assertIsNone(gs.worktree_gitdir(wt, env.repo))
        finally:
            env.cleanup()

    def test_extra_args_allowlist(self):
        import gatehouse.jobs as jobs
        cfg = mock.Mock(tools={"render": {}})
        ok = ["--effort", "low", "--max-turns", "40", "--keep-going", "--base", "main", "--context", "a.py", "b.py",
              "--link", "node_modules", "--tool", "render", "--guard", "python3 t.py",
              "--require-exports", "a.py:run;src/b.py:one,two"]
        self.assertEqual(jobs.check_extra_args(ok, cfg), ok)
        for bad in (["--repo", "/etc"], ["--rep", "/etc"], ["--check", "true"], ["--brief-file", "/etc/passwd"],
                    ["--context", "/etc/passwd"], ["--context", "../x"], ["--base", "HEAD; touch x"], ["--base", "--orphan"],
                    ["--require-exports", "file.py"], ["--require-exports", "../other.py:run"], ["--link", ".git"],
                    ["--link", "../../.ssh"], ["--tool", "unknown"], ["--max-turns", "9; x"], ["--effort"]):
            with self.assertRaises(jobs.JobError, msg=bad):
                jobs.check_extra_args(bad, cfg)

    def test_worker_has_no_prefix_flags(self):
        p = subprocess.run([PY, "-m", "gatehouse.worker", "--rep", "/x", "--name", "n", "--owned", "a", "--check", "c"],
                           cwd=str(ROOT), capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=str(ROOT)))
        self.assertNotEqual(p.returncode, 0); self.assertIn("--rep", p.stderr)

    def test_wait_and_names(self):
        import gatehouse.jobs as jobs
        self.assertIsNone(jobs.NAME_RE.match("evil\n"))
        for t in (float("nan"), float("inf"), -1, "x"):
            with self.assertRaises(jobs.JobError):
                jobs.wait(["a"], timeout=t, cfg=mock.Mock())
        with self.assertRaises(jobs.JobError):
            jobs.wait([], timeout=1, cfg=mock.Mock())

    def test_env_deny_list_beats_the_allow_list(self):
        import gatehouse.config as config
        for k in ("LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH", "GIT_CONFIG_COUNT", "PATH", "NODE_OPTIONS", "BASH_ENV",
                  "GATEHOUSE_CONFIG", "GATEHOUSE_HOME", "GATEHOUSE_JOB_ENV", "GATEHOUSE_WORKER_CMD"):
            self.assertFalse(config.job_env_ok(k), k)
        for k in ("GATEHOUSE_MODEL", "GATEHOUSE_URL", "EXAMPLE_DATA"):
            self.assertTrue(config.job_env_ok(k), k)
        home = tempfile.mkdtemp(prefix="gatehouse-test-")
        try:
            (pathlib.Path(home) / "config.toml").write_text('job_env_allow = ["LD_PRELOAD", "MY_KEY"]\n')
            p = subprocess.run([PY, "-c", "from gatehouse.config import load; print(load().job_env_allow)"], cwd=str(ROOT),
                               capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=str(ROOT), GATEHOUSE_HOME=home))
            self.assertEqual(p.stdout.strip(), "['MY_KEY']", p.stderr)
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def test_home_is_private(self):
        import gatehouse.config as config
        d = pathlib.Path(tempfile.mkdtemp(prefix="gatehouse-test-"))
        try:
            h = d / "home"; config.ensure_home(h)
            self.assertEqual(stat.S_IMODE(h.stat().st_mode), 0o700)
            h.chmod(0o755); config.ensure_home(h)
            self.assertEqual(stat.S_IMODE(h.stat().st_mode), 0o700, "an existing readable home is tightened")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_dispatcher_sets_broken_specs_aside(self):
        import gatehouse.dispatch as dispatch
        self.assertTrue(dispatch.spec_problem({"name": "../x", "repo": "/"}))
        self.assertTrue(dispatch.spec_problem({"name": "ok", "repo": "/", "env": ["x"]}))
        self.assertTrue(dispatch.spec_problem({"name": "ok", "repo": "/", "env": {"X": "bad\0value"}}))
        self.assertTrue(dispatch.spec_problem({"name": "ok", "repo": "/", "args": ["bad\0value"]}))
        self.assertTrue(dispatch.spec_problem({"repo": "/"}))
        self.assertEqual(dispatch.spec_problem({"name": "ok", "repo": "/", "args": ["--x"], "env": {"A": "b"}}), "")

    def test_web_fetch_connects_only_to_the_address_it_checked(self):
        import gatehouse.netsafe as ns
        public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 80))]
        local = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
        answers = [public, local]   # a rebinding host: public for the first lookup, loopback after
        with mock.patch.object(ns.socket, "getaddrinfo", side_effect=lambda *a, **k: answers.pop(0) if answers else local):
            self.assertTrue(ns.public_url("http://rebind.example/"))     # the first lookup looks public
            with self.assertRaises(OSError):
                ns.pinned_connect(("rebind.example", 80))                 # the connection lookup is checked again
        connected = []
        with mock.patch.object(ns.socket, "getaddrinfo", return_value=public), \
             mock.patch.object(ns.socket.socket, "connect", lambda self, sa: connected.append(sa)):
            ns.pinned_connect(("example.org", 80)).close()
        self.assertEqual(connected, [("93.184.215.14", 80)])
        self.assertFalse(ns.is_public("::ffff:127.0.0.1"))


if __name__ == "__main__":
    unittest.main()
