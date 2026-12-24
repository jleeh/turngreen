"""Nothing is tied to one machine or model.
  sandbox    no built-in looser profile. A deployment defines its own (network, pid, hide, expose, env, devices)
  GPU stats  an opt-in adapter (gpu = "nvidia_smi"), like the engine adapter
  tuning     safe defaults, plus [tuning] and per-model [models.NAME] profiles
  endpoint   url with or without /v1, and api_key_env for hosted APIs
"""
import json, os, pathlib, tempfile, unittest
from tests.harness.fixture import Env, PY
from tests.harness.mockllm import MockLLM

FINISH = {"name": "finish", "args": {}}


class Base(unittest.TestCase):
    def setUp(self):
        self.env = Env(); self.llm = None

    def tearDown(self):
        if self.llm:
            self.llm.close()
        self.env.cleanup()

    def go(self, calls=(), name="n1", config="", url=None, **env):
        cfg = self.env.tmp / "config.toml"; cfg.write_text(config)
        self.llm = MockLLM([{"calls": [c]} for c in calls] + [{"calls": [FINISH]}])
        u = self.llm.url if url is None else url.replace("MOCK", self.llm.url)
        cfg.write_text(config.replace("MOCK", self.llm.url))
        return self.env.run(u, name, ("--max-turns", str(len(calls) + 1)), TURNGREEN_CONFIG=cfg, **env)

    def first(self):
        return self.llm.streamed()[0]

    def tool_out(self):
        return [m["content"] for m in self.llm.requests[-1]["messages"] if m.get("role") == "tool"]


class Tuning(Base):
    def test_defaults_send_no_model_specific_fields(self):
        self.go()
        b = self.first()
        self.assertEqual(b["max_tokens"], 4096)
        for k in ("temperature", "reasoning_effort", "chat_template_kwargs"):
            self.assertNotIn(k, b)

    def test_tuning_from_config(self):
        self.go(config="[tuning]\nmax_tokens = 16000\ntemperature = 1.0\nreasoning_effort = true\n")
        b = self.first()
        self.assertEqual((b["max_tokens"], b["temperature"], b["reasoning_effort"]), (16000, 1.0, "low"))
        self.assertEqual(b["chat_template_kwargs"], {"reasoning_effort": "low"})

    def test_per_model_profile(self):
        cfg = '[models.big]\nurl = "MOCK"\n[models.big.tuning]\nmax_tokens = 777\n[models.small]\nurl = "http://127.0.0.1:9"\n'
        rc, s, p = self.go(config=cfg, url="", TURNGREEN_MODEL="big")
        self.assertTrue(self.llm.streamed(), p.stdout[-500:] + p.stderr[-800:])
        b = self.first()
        self.assertEqual((b["model"], b["max_tokens"]), ("big", 777))

    def test_url_with_v1_and_api_key(self):
        rc, s, p = self.go(config='api_key_env = "MY_TEST_KEY"\n', url="MOCK/v1", MY_TEST_KEY="sk-xyz")
        self.assertTrue(self.llm.streamed(), p.stderr[-800:])
        self.assertEqual(self.llm.meta[0]["path"], "/v1/chat/completions")
        self.assertEqual(self.llm.meta[0]["auth"], "Bearer sk-xyz")
        rc, s, p = self.go(name="n2", config='api_key_env = "MY_TEST_KEY"\n')
        self.assertEqual((rc, s.get("status")), (2, "setup_error"), "a configured key that is missing stops the run")


class SandboxProfiles(Base):
    def test_only_strict_is_built_in(self):
        from turngreen.config import SANDBOX_PROFILES
        self.assertEqual(list(SANDBOX_PROFILES), ["strict"])

    def test_profile_knobs(self):
        outer = pathlib.Path(tempfile.mkdtemp(prefix="gh-hide-")); (outer / "secret.txt").write_text("hidden-xyz")
        (outer / "bridge").mkdir(); (outer / "bridge" / "sock.txt").write_text("bridge-ok")
        cfg = (f'[sandbox.repos]\n"{self.env.repo}" = "bridged"\n[sandbox.profiles.bridged]\nnetwork = true\npid = false\n'
               f'hide = ["{outer}"]\nexpose = ["{outer}/bridge"]\nenv = ["MY_BRIDGE"]\n')
        cmd = f"cat {outer}/secret.txt 2>&1; cat {outer}/bridge/sock.txt; echo B=$MY_BRIDGE; echo x > {outer}/bridge/w && echo EXPOSED-RW"
        self.go([{"name": "run_shell", "args": {"cmd": cmd}}], config=cfg, MY_BRIDGE="on")
        out = self.tool_out()[0]
        self.assertNotIn("hidden-xyz", out); self.assertIn("bridge-ok", out); self.assertIn("B=on", out); self.assertIn("EXPOSED-RW", out)
        live = [json.loads(l) for l in (self.env.gh / "live" / "n1.jsonl").read_text().splitlines() if l.strip()]
        self.assertIn("sandbox: bridged", [e.get("text") for e in live])


class Adapters(unittest.TestCase):
    def test_stats_are_opt_in(self):
        import turngreen.adapters as ad
        self.assertEqual(ad.gpu_stats(""), {}); self.assertEqual(ad.gpu_stats("nope"), {})
        self.assertEqual(ad.engine_stats({"kind": ""}), {})
        self.assertIn("nvidia_smi", ad.GPU_ADAPTERS); self.assertIn("sglang_docker_logs", ad.ENGINE_ADAPTERS)


if __name__ == "__main__":
    unittest.main()
