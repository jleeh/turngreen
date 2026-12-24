"""A finished job can release its checkout while the branch and the review survive."""
import pathlib
import unittest

from turngreen import cleanup, config, jobs
from tests.harness.fixture import Env, git
from tests.harness.mockllm import MockLLM
from tests.test_worker_e2e import FIX, FINISH


class Cleanup(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.addCleanup(self.env.cleanup)
        self.env.gh.mkdir()
        (self.env.gh / "config.toml").write_text('cleanup_worktrees = true\n')

    def run_job(self, *args, calls=(FIX, FINISH)):
        model = MockLLM([{"calls": [c]} for c in calls])
        self.addCleanup(model.close)
        rc, summary, p = self.env.run(model.url, "job", args=args)
        self.assertIn(rc, (0, 1, 3), p.stderr[-1000:])
        return summary

    def test_success_branch_survives(self):
        summary = self.run_job()
        self.assertEqual(summary["status"], "pass")
        self.assertFalse(self.env.worktree("job").exists())
        self.assertEqual(summary["cleanup"], "removed")
        self.assertEqual(self.env.live_events("job")[-1]["cleanup"], "removed")
        self.assertNotIn(str(self.env.worktree("job")), git(self.env.repo, "worktree", "list").stdout)
        self.assertIn("return a + b", git(self.env.repo, "show", "turngreen/job:calc.py").stdout)
        self.assertIn("return a - b", (self.env.repo / "calc.py").read_text())

    def test_failure_committed_before_cleanup(self):
        wrong = {"name": "replace_in_file", "args": dict(FIX["args"], new="return a * b")}
        summary = self.run_job("--max-turns", "2", calls=(wrong, FINISH))
        self.assertEqual(summary["status"], "fail")
        self.assertFalse(self.env.worktree("job").exists())
        self.assertIn("return a * b", git(self.env.repo, "show", "turngreen/job:calc.py").stdout)

    def test_already_passing(self):
        summary = self.run_job("--check", "true")
        self.assertEqual(summary["status"], "already_passes")
        self.assertFalse(self.env.worktree("job").exists())

    def test_job_can_request_checkout(self):
        self.assertEqual(jobs.check_extra_args(["--keep-worktree"], config.load()), ["--keep-worktree"])
        summary = self.run_job("--check", "true", "--keep-worktree")
        self.assertEqual(summary["status"], "already_passes")
        self.assertTrue(self.env.worktree("job").is_dir())

    def test_guard_base_does_not_replace_another_job(self):
        other = self.env.worktree("job.guardbase")
        result = git(self.env.repo, "worktree", "add", "-b", "turngreen/job.guardbase", str(other))
        self.assertEqual(result.returncode, 0, result.stderr)
        (other / "notes").write_text("keep")
        summary = self.run_job("--check", "true", "--guard", "true", "--guard-base", "HEAD")
        self.assertEqual(summary["status"], "already_passes")
        self.assertEqual((other / "notes").read_text(), "keep")

    def test_invalid_guard_base_is_a_setup_error(self):
        rc, summary, _ = self.env.run("http://127.0.0.1:9", "job",
                                      args=("--check", "true", "--guard", "true", "--guard-base", "no-such-base"))
        self.assertEqual((rc, summary.get("status")), (2, "setup_error"))
        self.assertTrue(self.env.worktree("job").is_dir())

    def test_linked_dependency_target_survives(self):
        src = self.env.repo / "deps"
        src.mkdir()
        (src / "library").write_text("keep")
        summary = self.run_job("--check", "true", "--link", "deps")
        self.assertEqual(summary["cleanup"], "removed")
        self.assertEqual((src / "library").read_text(), "keep")

    def test_same_name_cannot_replace_a_saved_branch(self):
        git(self.env.repo, "checkout", "-b", "turngreen/job")
        (self.env.repo / "calc.py").write_text("keep")
        git(self.env.repo, "commit", "-am", "saved")
        git(self.env.repo, "checkout", "master")
        rc, _, _ = self.env.run("http://127.0.0.1:9", "job", args=("--check", "true"))
        self.assertEqual(rc, 2)
        self.assertEqual(git(self.env.repo, "show", "turngreen/job:calc.py").stdout, "keep")

    def test_disabling_cleanup_does_not_make_saved_results_disposable(self):
        self.run_job("--check", "true", "--keep-worktree")
        notes = self.env.worktree("job") / "notes"
        notes.write_text("keep")
        before = self.env.live_events("job")
        (self.env.gh / "config.toml").write_text("cleanup_worktrees = false\n")
        rc, _, _ = self.env.run("http://127.0.0.1:9", "job", args=("--check", "true"))
        self.assertEqual(rc, 2)
        self.assertEqual(notes.read_text(), "keep")
        self.assertEqual(self.env.live_events("job"), before)

    def test_nested_report_from_check_is_archived(self):
        (self.env.gh / "config.toml").write_text(
            'cleanup_worktrees = true\ncleanup_archive = ["reports/check.json"]\n')
        summary = self.run_job("--check", "mkdir -p reports && echo '{}' > reports/check.json")
        self.assertEqual(summary["cleanup"], "removed")
        self.assertEqual((pathlib.Path(summary["artifacts"]) / "reports/check.json").read_text(), "{}\n")

    def test_scratch_survives(self):
        shot = {"name": "run_shell", "args": {"cmd": "mkdir .scratch && echo frame > .scratch/shot.txt"}}
        summary = self.run_job(calls=(shot, FIX, FINISH))
        self.assertEqual(summary["status"], "pass")
        self.assertFalse(self.env.worktree("job").exists())
        self.assertEqual((pathlib.Path(summary["artifacts"]) / ".scratch/shot.txt").read_text(), "frame\n")

    def test_archive_can_share_a_parent_with_unrelated_files(self):
        (self.env.gh / "config.toml").write_text(
            'cleanup_worktrees = true\ncleanup_archive = ["reports/summary.txt"]\n')
        summary = self.run_job("--check", "mkdir reports && echo keep > reports/summary.txt && echo stray > reports/other.txt")
        archive = pathlib.Path(summary["artifacts"])
        self.assertEqual((archive / "reports/summary.txt").read_text(), "keep\n")
        self.assertFalse((archive / "reports/other.txt").exists())


class CleanupSafety(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.addCleanup(self.env.cleanup)
        self.wt = self.env.worktree("example")
        self.branch = "turngreen/example"
        self.cfg = config.Config(home=self.env.gh, cleanup_worktrees=True, scratch=[".scratch"],
                                 cleanup_archive=[], cleanup_discard_ignored=[])
        result = git(self.env.repo, "worktree", "add", "-b", self.branch, str(self.wt))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.gd = pathlib.Path(git(self.wt, "rev-parse", "--absolute-git-dir").stdout.strip())

    def finish(self, **extra):
        summary = {"status": "pass", **extra}
        with (self.env.gh / "worktree.lock").open("a") as lock:
            cleanup.finish(self.cfg, self.wt, self.env.repo, self.gd, self.branch, summary, lock)
        return summary

    def test_uncommitted_and_staged_edits_survive(self):
        path = self.wt / "calc.py"
        path.write_text("keep")
        self.assertEqual(self.finish()["cleanup"], "kept local changes")
        git(self.wt, "add", "calc.py")
        self.assertEqual(self.finish()["cleanup"], "kept local changes")
        self.assertEqual(path.read_text(), "keep")

    def test_untracked_and_unknown_ignored_files_protect_checkout(self):
        path = self.wt / "notes"
        path.write_text("keep")
        self.assertEqual(self.finish()["cleanup"], "kept local changes")
        (self.env.repo / ".git/info/exclude").write_text("notes\n")
        self.assertEqual(self.finish()["cleanup"], "kept local changes")
        self.assertEqual(path.read_text(), "keep")

    def test_ignored_cache_and_archived_report(self):
        self.cfg.cleanup_archive = ["reports/test.json"]
        self.cfg.cleanup_discard_ignored = ["cache"]
        (self.env.repo / ".git/info/exclude").write_text("cache/\nreports/test.json\n")
        (self.wt / "cache").mkdir()
        (self.wt / "cache/large").write_text("rebuildable")
        (self.wt / "reports").mkdir()
        (self.wt / "reports/test.json").write_text("{}")
        s = self.finish()
        self.assertEqual(s["cleanup"], "removed")
        self.assertEqual((pathlib.Path(s["artifacts"]) / "reports/test.json").read_text(), "{}")

    def test_discard_list_never_discards_nonignored_edits(self):
        self.cfg.cleanup_discard_ignored = ["cache"]
        (self.wt / "cache").write_text("retain")
        self.assertEqual(self.finish()["cleanup"], "kept local changes")

    def test_ignored_parent_cannot_discard_a_requested_archive(self):
        self.cfg.cleanup_archive = ["cache/report.txt"]
        self.cfg.cleanup_discard_ignored = ["cache"]
        (self.env.repo / ".git/info/exclude").write_text("cache/\n")
        (self.wt / "cache").mkdir()
        report = self.wt / "cache/report.txt"
        report.write_text("keep")
        self.assertNotEqual(self.finish()["cleanup"], "removed")
        self.assertEqual(report.read_text(), "keep")

    def test_mixed_ignored_and_untracked_scratch_files(self):
        (self.env.repo / ".git/info/exclude").write_text("*.tmp\n")
        (self.wt / ".scratch").mkdir()
        for name in ("frame.png", "frame.tmp"):
            (self.wt / ".scratch" / name).write_text(name)
        s = self.finish()
        self.assertEqual(s["cleanup"], "removed")
        for name in ("frame.png", "frame.tmp"):
            self.assertEqual((pathlib.Path(s["artifacts"]) / ".scratch" / name).read_text(), name)

    def test_no_cleanup_of_unfinished_or_uncommitted_job(self):
        for options in [dict(status="cancelled"), dict(status="setup_error"), dict(commit_error="failed")]:
            self.assertEqual(self.finish(**options)["cleanup"], "kept incomplete job")
            self.assertTrue(self.wt.exists())

    def test_lock_and_branch_change(self):
        git(self.env.repo, "worktree", "lock", str(self.wt))
        self.assertEqual(self.finish()["cleanup"], "kept locked checkout")
        git(self.env.repo, "worktree", "unlock", str(self.wt))
        git(self.wt, "checkout", "-b", "manual")
        self.assertEqual(self.finish()["cleanup"], "kept unexpected branch")
        self.assertTrue(self.wt.exists())

    def test_changed_git_file(self):
        marker = self.wt / ".git"
        before = marker.read_bytes()
        try:
            marker.write_text("gitdir: /no/such/checkout")
            self.assertEqual(self.finish()["cleanup"], "kept unverified checkout")
        finally:
            marker.write_bytes(before)

    def test_scratch_link_does_not_move_or_delete_target(self):
        target = self.env.tmp / "important"
        target.write_text("keep")
        (self.wt / ".scratch").symlink_to(target)
        self.assertEqual(self.finish()["cleanup"], "kept unsafe output path")
        self.assertEqual(target.read_text(), "keep")
