"""Engine stats read the first RUNNING container of the configured list (when several are configured, switching containers must not
blank the watch page's tok/s and streams)."""
import subprocess, unittest
from unittest import mock
import gatehouse.adapters as a

LINE = ("[x] Decode batch, #running-req: 2, #full token: 1, cuda graph: True, gen throughput (token/s): 250.50, #queue-req: 1\n")


def fake_run(running):
    def run(cmd, **kw):
        if cmd[:2] == ["docker", "inspect"] and "{{.State.Running}}" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "true\n" if cmd[-1] == running else "false\n", "")
        if cmd[:2] == ["docker", "logs"]:
            return subprocess.CompletedProcess(cmd, 0, LINE if cmd[-1] == running else "", "")
        return subprocess.CompletedProcess(cmd, 1, "", "")
    return run


class EngineAdapter(unittest.TestCase):
    def stats(self, running, e):
        with mock.patch.object(a.subprocess, "run", side_effect=fake_run(running)), mock.patch.object(a, "_docker_model", return_value=None):
            return a.engine_stats(e)

    def test_reads_the_running_container_of_the_list(self):
        d = self.stats("model-b", {"kind": "sglang_docker_logs", "container": "model-a", "containers": ["model-b", "model-a"]})
        self.assertEqual((d["tok_s"], d["running"], d["queued"]), (250.5, 2, 1))

    def test_single_container_still_works(self):
        d = self.stats("model-a", {"kind": "sglang_docker_logs", "container": "model-a"})
        self.assertEqual(d["running"], 2)

    def test_log_failure_is_not_an_idle_engine(self):
        result = subprocess.CompletedProcess([], 1, "", "unavailable")
        with mock.patch.object(a, "_running_container", return_value="model"), mock.patch.object(a, "_docker_model"), \
                mock.patch.object(a.subprocess, "run", return_value=result):
            self.assertNotIn("running", a.engine_stats({"kind": "sglang_docker_logs", "container": "model"}))

    def test_model_path_equals_form(self):
        self.assertEqual(a.model_from_inspect({"Args": ["--model-path=/models/sample"]}), "sample")

    def test_nothing_running_gives_no_numbers(self):
        d = self.stats("none", {"kind": "sglang_docker_logs", "container": "model-a", "containers": ["model-b", "model-a"]})
        self.assertNotIn("tok_s", d)


if __name__ == "__main__":
    unittest.main()
