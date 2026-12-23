"""Watch page scrolling and the model label.

Contract:
  .pane .pb                     computed scrollbar-width "thin" and a visible scrollbar track when the log overflows
  page                          document scrollHeight <= innerHeight on the desktop layout (1600x900, 1280x800), on the wall and
                                with a past run pinned, and also when the header grows (wraps)
  #engine                       shows gpu.model (the served model) when the engine reports one, else the configured model name
  adapters.model_from_inspect   the folder name behind --model-path (the mount source if it is a mount), "" without one
"""
import time, unittest
from tests.test_ui import Page, MODEL


class Scroll(Page):
    def setUp(self):
        super().setUp()
        now = time.time()
        evs = self.ended("fail1", "fail", now)
        long = [{"t": now - 298 + i * 0.01, "type": "turn", "n": i, "elapsed_min": 0} for i in range(2, 400)]
        self.write_live("fail1", evs[:2] + long + evs[2:])

    def view(self, b, w, h):
        b.cmd("Emulation.setDeviceMetricsOverride", session=True, width=w, height=h, deviceScaleFactor=1, mobile=False)
        time.sleep(1.5)

    def overflow(self, b):
        return b.js("document.documentElement.scrollHeight - innerHeight")

    def test_no_page_scrollbar_on_desktop(self):
        b = self.page()
        for w, h in [(1600, 900), (1280, 800)]:
            self.view(b, w, h)
            self.assertLessEqual(self.overflow(b), 0, f"wall at {w}x{h}")
        sel = self.pin(b, "fail1"); time.sleep(1.5)
        for w, h in [(1600, 900), (1280, 800)]:
            self.view(b, w, h)
            self.assertLessEqual(self.overflow(b), 0, f"past run at {w}x{h}")
        b.js("document.querySelector('header').style.minHeight = '90px'"); time.sleep(0.5)
        self.assertLessEqual(self.overflow(b), 0, "taller (wrapped) header")
        self.assertGreater(b.js(f"document.querySelector('{sel}').getBoundingClientRect().height"), 300)

    def test_past_run_log_has_a_scrollbar(self):
        b = self.page(); self.view(b, 1600, 900)
        sel = self.pin(b, "fail1")
        pb = f"document.querySelector('{sel} .pb')"
        b.wait(f"{pb}.scrollHeight > {pb}.clientHeight + 500")
        self.assertEqual(b.js(f"getComputedStyle({pb}).scrollbarWidth"), "thin")
        self.assertGreater(b.js(f"{pb}.offsetWidth - {pb}.clientWidth"), 0, "a scrollbar track takes space, so it is shown")
        b.js(f"{pb}.scrollTop = 0"); time.sleep(0.2)
        self.assertEqual(b.js(f"{pb}.scrollTop"), 0, "the log can be scrolled to the top")

    def test_engine_label_prefers_served_model(self):
        b = self.page()
        b.wait(f"document.querySelector('#engine').textContent.includes('{MODEL}')")
        b.js("render({...lastD, gpu: {...lastD.gpu, model: 'Real-Model-7B', engine: 'eng'}})")
        self.assertEqual(b.js("document.querySelector('#engine').textContent"), "Real-Model-7B · eng")
        self.assertIn(MODEL, b.js("document.querySelector('#engine').title"))

    def test_favicon_is_the_logo_and_leaks_no_markup(self):
        # an unescaped quote in the data URI once ended the href early and printed the rest of the SVG on the page
        b = self.page()
        self.assertTrue(b.js("document.querySelector('link[rel=icon]').href.startsWith('data:image/svg+xml,')"))
        self.assertEqual(b.js("document.querySelectorAll('head link[rel=icon]').length"), 1)
        self.assertNotIn("svg", b.js("document.body.innerText.slice(0, 400)"))


class Inspect(unittest.TestCase):
    def test_model_from_inspect(self):
        from gatehouse.adapters import model_from_inspect
        mounted = {"Args": ["--model-path", "/model", "--served-model-name", "alias"],
                   "Mounts": [{"Source": "/srv/models/Some-Model-26B", "Destination": "/model"}]}
        self.assertEqual(model_from_inspect(mounted), "Some-Model-26B")
        self.assertEqual(model_from_inspect({"Args": ["--model-path", "org/Hub-Model/"], "Mounts": []}), "Hub-Model")
        self.assertEqual(model_from_inspect({"Args": ["--port", "1"]}), "")
        self.assertEqual(model_from_inspect({"Args": ["--model-path"]}), "")


del Page   # imported for subclassing only: discovery must not collect its tests again in this module

if __name__ == "__main__":
    unittest.main()
