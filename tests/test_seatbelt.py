"""The Seatbelt profile (macOS) is built from the same profile data as the bubblewrap one. These tests read the generated
profile text, so they run on every OS. The behavior tests in tests/test_sandbox.py run on macOS against the real sandbox-exec.

Contract:
  backend          "auto" picks seatbelt on macOS and bwrap elsewhere. [sandbox] backend in the config FILE overrides it
  profile order    deny by default. The deny of $HOME comes BEFORE the allows of toolchains, repo and worktree (last match wins)
  strict           no network rule, signals and process details only for the same sandbox, writes only to worktree and tmp
  looser profile   network = true adds network and DNS services. pid = false allows signals. seatbelt = [...] lines are appended
  paths            each path appears as given and resolved (/tmp is /private/tmp on macOS). Quotes in paths are escaped
"""
import os, pathlib, tempfile, unittest
from unittest import mock

import gatehouse.sandbox as sb
from gatehouse.config import SANDBOX_STRICT


class Cfg:
    def __init__(self, home, **over):
        self.home = str(home / ".gatehouse"); self.queue_dir = self.home + "/queue"
        self.writable_globs = []; self.job_env_allow = ["GATEHOUSE_URL"]
        self.sandbox = {"backend": "auto", "default": "strict", "home_ro": [".asdf"], "env": ["PATH"], "repos": {},
                        "profiles": {"strict": dict(SANDBOX_STRICT), **over}}


class SeatbeltProfile(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="gatehouse-sb-"))
        self.home = self.tmp / "home"; self.home.mkdir()
        self.cfg = Cfg(self.home)
        self.repo, self.wt, self.t = self.tmp / "repo", self.home / ".gatehouse/wt/j", self.home / ".gatehouse/tmp/j"

    def text(self, P=None):
        return sb.seatbelt_profile(self.cfg, self.repo, self.wt, P or dict(SANDBOX_STRICT), str(self.t), str(self.home))

    def test_backend_choice(self):
        with mock.patch.object(sb.sys, "platform", "darwin"):
            self.assertEqual(sb.backend(self.cfg), "seatbelt")
        with mock.patch.object(sb.sys, "platform", "linux"):
            self.assertEqual(sb.backend(self.cfg), "bwrap")
        self.cfg.sandbox["backend"] = "seatbelt"
        with mock.patch.object(sb.sys, "platform", "linux"):
            self.assertEqual(sb.backend(self.cfg), "seatbelt")

    def test_report_globs_only_make_repo_files_writable(self):
        self.repo.mkdir()
        report = self.repo / "results.txt"
        report.write_text("ok")
        outside = self.tmp / "other.txt"
        outside.write_text("leave alone")
        (self.repo / "link.txt").symlink_to(outside)
        (self.repo / "folder.txt").mkdir()
        self.cfg.writable_globs = ["*.txt", "../other.txt"]
        write = next(l for l in self.text().splitlines() if l.startswith("(allow file-write* (subpath"))
        self.assertIn(str(report), write)
        self.assertNotIn("other.txt", write)
        self.assertNotIn("folder.txt", write)
        self.assertNotIn("link.txt", write)

    def test_strict_order_and_rules(self):
        lines = self.text().splitlines()
        self.assertEqual(lines[:2], ["(version 1)", "(deny default)"])
        deny = next(i for i, l in enumerate(lines) if l.startswith("(deny file-read*"))
        allow_read = next(i for i, l in enumerate(lines) if l.startswith("(allow file-read* (subpath"))
        write = next(i for i, l in enumerate(lines) if l.startswith("(allow file-write* (subpath"))
        self.assertIn(f'(subpath "{self.home}")', lines[deny])
        self.assertLess(deny, allow_read, "an allow inside $HOME must come after the deny of $HOME")
        for p in (self.home / ".asdf", self.repo, self.wt):
            self.assertIn(f'(subpath "{p}")', lines[allow_read])
        self.assertIn(f'(subpath "{self.wt}")', lines[write]); self.assertIn(f'(subpath "{self.t}")', lines[write])
        meta = next(i for i, l in enumerate(lines) if l.startswith("(allow file-read-metadata"))
        self.assertTrue(deny < meta < allow_read, "parent lookups are opened after the deny, before the paths")
        for d in (self.home, self.home / ".gatehouse", self.home / ".gatehouse/wt"):
            self.assertIn(f'(literal "{d}")', lines[meta])
        self.assertNotIn("(subpath", lines[meta], "only the parent folders themselves, not what is in them")
        self.assertNotIn(str(self.repo), lines[write], "the live repo stays read-only")
        text = "\n".join(lines)
        self.assertNotIn("network", text)
        self.assertIn("(allow signal (target same-sandbox))", text)
        self.assertIn("(allow process-info* (target same-sandbox))", text)
        self.assertNotIn("launchservices", text.lower(), "LaunchServices opens apps outside the sandbox")

    def test_dot_git_read_only_and_no_app_preferences(self):
        text = self.text()
        self.assertIn(f'(deny file-write* (literal "{self.wt}/.git")', text)
        last_write_allow = max(i for i, l in enumerate(text.splitlines()) if l.startswith("(allow file-write* (subpath"))
        deny_git = next(i for i, l in enumerate(text.splitlines()) if l.startswith("(deny file-write* (literal"))
        self.assertGreater(deny_git, last_write_allow, "the .git deny must come after the worktree allow (last match wins)")
        self.assertNotIn("user-preference-read", text)
        self.assertNotIn("cfprefsd", text)

    def test_mac_temp_folders_hidden(self):
        with mock.patch.object(sb.sys, "platform", "darwin"), \
             mock.patch.dict(os.environ, {"TMPDIR": "/var/folders/ab/cdef123/T/"}):
            deny = next(l for l in self.text().splitlines() if l.startswith("(deny file-read*"))
        self.assertIn('(subpath "/private/tmp")', deny)
        self.assertIn('/var/folders/ab/cdef123")', deny)

    def test_looser_profile(self):
        P = dict(SANDBOX_STRICT, network=True, pid=False, seatbelt=["(allow iokit-open)"], home_rw=[".cache/x"])
        text = self.text(P)
        self.assertIn("(allow network* system-socket)", text)
        self.assertIn("com.apple.dnssd.service", text)
        self.assertIn("(allow signal)", text)
        self.assertEqual(text.strip().splitlines()[-1], "(allow iokit-open)")
        write = next(l for l in text.splitlines() if l.startswith("(allow file-write* (subpath"))
        self.assertIn(f'(subpath "{self.home}/.cache/x")', write)

    def test_paths_resolved_and_quoted(self):
        link = self.tmp / "repo-link"; self.repo.mkdir(); link.symlink_to(self.repo)
        odd = self.tmp / 'we"ird'; odd.mkdir()
        text = sb.seatbelt_profile(self.cfg, link, self.wt, dict(SANDBOX_STRICT, ro=[str(odd)]), str(self.t), str(self.home))
        self.assertIn(f'(subpath "{link}")', text); self.assertIn(f'(subpath "{os.path.realpath(self.repo)}")', text)
        self.assertIn('we\\"ird', text)

    def test_gatehouse_home_outside_home_is_hidden(self):
        outside = self.tmp / "gh"; outside.mkdir(); self.cfg.home = str(outside); self.cfg.queue_dir = str(outside / "queue")
        deny = next(l for l in self.text().splitlines() if l.startswith("(deny file-read*"))
        self.assertIn(f'(subpath "{os.path.realpath(outside)}")', deny)

    def test_argv_clears_env(self):
        with mock.patch.object(sb, "SANDBOX_EXEC", "/bin/sh"), mock.patch.dict(os.environ, {"SECRET_TOKEN": "x", "PATH": "/bin"}):
            argv = sb._seatbelt_argv("echo hi", self.cfg, self.repo, self.wt, dict(SANDBOX_STRICT))
        self.assertEqual(argv[:2], ["/usr/bin/env", "-i"])
        self.assertIn("PATH=/bin", argv); self.assertFalse(any(a.startswith("SECRET_TOKEN=") for a in argv))
        i = argv.index("/bin/sh")
        self.assertEqual(argv[i + 1], "-p"); self.assertEqual(argv[i + 3:], ["/bin/bash", "-c", "echo hi"])
        self.assertTrue(any(a.startswith("TMPDIR=") for a in argv))


if __name__ == "__main__":
    unittest.main()
