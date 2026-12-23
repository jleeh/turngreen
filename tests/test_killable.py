"""killable.run: a timeout must end the call and every process it started, even one that left the process group.

A child in its own session can hold the output pipe after the group kill. Without the pipe-holder sweep, run() never returns.
"""
import os, subprocess, time, unittest, uuid
from gatehouse import killable


def alive(tag):
    out = subprocess.run(["pgrep", "-f", tag], capture_output=True, text=True).stdout.split()
    return [int(x) for x in out if int(x) != os.getpid()]


class Killable(unittest.TestCase):
    def test_fast_command_returns_output(self):
        r = killable.run("echo hello; echo oops >&2", timeout=10)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "hello")
        self.assertEqual(r.stderr.strip(), "oops")

    def test_timeout_kills_group(self):
        tag = f"sleep {300 + uuid.uuid4().int % 1000}.{os.getpid()}"
        t0 = time.time()
        with self.assertRaises(subprocess.TimeoutExpired):
            killable.run(f"{tag} & wait", timeout=1)
        self.assertLess(time.time() - t0, 8)
        time.sleep(0.3)
        self.assertEqual(alive(tag), [])

    @unittest.skipUnless(os.path.isdir("/proc"), "pipe holders are found through /proc")
    def test_timeout_kills_escaped_pipe_holder(self):
        # setsid puts the child in a new session: killpg on the shell's group does not reach it, and it keeps stdout open
        tag = f"sleep {400 + uuid.uuid4().int % 1000}.{os.getpid()}"
        t0 = time.time()
        with self.assertRaises(subprocess.TimeoutExpired) as cm:
            killable.run(f"echo started; setsid {tag} & sleep 600", timeout=1)
        self.assertLess(time.time() - t0, 8, "run() must return soon after the timeout")
        self.assertIn("started", cm.exception.output or "")
        time.sleep(0.3)
        self.assertEqual(alive(tag), [], "the escaped child must be killed")


if __name__ == "__main__":
    unittest.main()
