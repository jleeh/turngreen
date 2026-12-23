"""view_image (vision models): the tool exists only for profiles with tuning vision = true, the image reaches the model as an
image_url part in a user message after the tool results, and only the newest image stays in the history.
"""
import base64, unittest
from tests.harness.fixture import Env, git
from tests.harness.mockllm import MockLLM

# 2x2 red PNG
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGP8z8DAwMDAxMDAwMDAAAANHQEDasKb6QAAAABJRU5ErkJggg==")
FIX = {"name": "replace_in_file", "args": {"path": "calc.py", "old": "return a - b", "new": "return a + b"}}
LOOK = {"name": "view_image", "args": {"path": "shot.png"}}
FINISH = {"name": "finish", "args": {}}


def image_msgs(req):
    return [m for m in req["messages"] if m["role"] == "user" and isinstance(m.get("content"), list)]


class Vision(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        (self.env.repo / "shot.png").write_bytes(PNG)
        git(self.env.repo, "add", "shot.png"); git(self.env.repo, "commit", "-qm", "shot")
        self.env.gh.mkdir(parents=True, exist_ok=True)
        (self.env.gh / "config.toml").write_text('[models."vis"]\n[models."vis".tuning]\nvision = true\n')
        self.llm = None

    def tearDown(self):
        if self.llm:
            self.llm.close()
        self.env.cleanup()

    def test_image_reaches_the_model_and_only_newest_kept(self):
        self.llm = MockLLM([{"calls": [LOOK]}, {"calls": [LOOK]}, {"calls": [FIX]}, {"calls": [FINISH]}])
        rc, s, p = self.env.run(self.llm.url, "v1", GATEHOUSE_MODEL="vis")
        self.assertEqual(rc, 0, p.stderr[-2000:])
        self.assertEqual(s["status"], "pass")
        reqs = self.llm.streamed()
        self.assertIn("view_image", [t["function"]["name"] for t in reqs[0]["tools"]])
        second = image_msgs(reqs[1])
        self.assertEqual(len(second), 1, "one image message after the first view_image")
        parts = second[0]["content"]
        self.assertTrue(any(x.get("type") == "image_url" and x["image_url"]["url"].startswith("data:image/") for x in parts))
        url = next(x["image_url"]["url"] for x in parts if x.get("type") == "image_url")
        header, data = url.split(",", 1)
        self.assertEqual(header, "data:image/png;base64" if base64.b64decode(data) == PNG else "data:image/jpeg;base64")
        self.assertEqual(len(image_msgs(reqs[2])), 1, "older image message replaced, only the newest kept")

    def test_no_tool_without_vision(self):
        self.llm = MockLLM([{"calls": [LOOK, {"name": "web_fetch", "args": {"url": "invalid"}}]},
                            {"calls": [FIX]}, {"calls": [FINISH]}])
        rc, s, p = self.env.run(self.llm.url, "v2")
        self.assertEqual(rc, 0, p.stderr[-2000:])
        self.assertNotIn("view_image", [t["function"]["name"] for t in self.llm.streamed()[0]["tools"]])
        self.assertFalse(image_msgs(self.llm.streamed()[1]))
        results = [m["content"] for m in self.llm.streamed()[1]["messages"] if m["role"] == "tool"]
        self.assertTrue(all("unknown tool" in r for r in results), results)

    def test_view_image_rejects_non_images(self):
        self.llm = MockLLM([{"calls": [{"name": "view_image", "args": {"path": "calc.py"}}]}, {"calls": [FIX]}, {"calls": [FINISH]}])
        rc, s, p = self.env.run(self.llm.url, "v3", GATEHOUSE_MODEL="vis")
        self.assertEqual(rc, 0, p.stderr[-2000:])
        self.assertEqual(image_msgs(self.llm.streamed()[1]), [], "no image message for a rejected file")


if __name__ == "__main__":
    unittest.main()
