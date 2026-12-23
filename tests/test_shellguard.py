"""run_shell refuses recursive scans of filesystem roots, mount points and top-level folders outside the worktree."""
import os, tempfile, unittest
from gatehouse.shellguard import broad_scan

WT = os.path.join(tempfile.gettempdir(), "wt", "job1")


class ShellGuard(unittest.TestCase):
    def test_refuses_root_scans(self):
        for cmd in ["find / -name x", "find /mnt -name x", "find /mnt/disk -name '*.py'", "du -sh /home", "grep -rn foo /usr",
                    "grep -R foo ~", "ls -lR /", "rg foo /opt", "cd x && find / -name a | head", "timeout 60 find / -name x",
                    "find $HOME -name x", "tree /home/user"]:
            self.assertIsNotNone(broad_scan(cmd, WT), cmd)

    def test_allows_worktree_and_specific_folders(self):
        for cmd in ["find . -name '*.js'", "grep -rn foo src", "git grep foo", "ls -la /mnt", "cat /etc/hostname",
                    "find /opt/tool/share/addons/exporter -name '*.py'", f"find {WT}/src -name x", "grep -n foo /etc/passwd",
                    "node scripts/check.mjs", "du -sh public/assets",
                    f"find {tempfile.gettempdir()} -name x", f"find {tempfile.gettempdir()}/scratch -name y"]:
            self.assertIsNone(broad_scan(cmd, WT), cmd)


if __name__ == "__main__":
    unittest.main()
