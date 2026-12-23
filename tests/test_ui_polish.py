"""Watch page layout at desktop and phone sizes, light and dark.

Contract (in addition to tests/test_ui.py):
  wall                              every running run has a pane at once (no cap, stable order). At 1600x900 six panes fit on
                                     one screen, each at least 360 px wide
  .pane[data-n=N] .pn               the run name in the pane header: full text, not clipped (scrollWidth <= clientWidth)
  .pane[data-n=N] .flag, .tile[data-n=N] .flag
                                     one for each health flag of a running run (tiles get data-n too)
  board                              items with status merged or rejected fold into one <details class="board-done"> (closed by
                                     default, the summary shows the count). Other items stay listed. The first .run is within the
                                     first screen at 1600x900 and at 390x844.
  #queue .q[data-n=N]                every job from GET v1/jobs whose state is waiting or queued, with the state in its text.
                                     It refreshes at least every 5 s. Nothing else is listed there
  .actform textarea                  has a non-empty placeholder. Ctrl+Enter (or Cmd+Enter) in it sends, like the Send button
  dark theme                         getComputedStyle(documentElement).colorScheme contains "dark" (for the OS setting and
                                     for the Theme button's data-theme="dark"). It is "light" when the theme is light
"""
import json, time
from tests.test_ui import Page, idle_events

LONG = ["hf-kit-warehouse-6", "hf-character-import-3", "hf-map-docks-generator-5", "hf-ui-inventory-4", "hf-terrain-erosion-2"]


class Polish(Page):
    def setUp(self):
        super().setUp()
        now = time.time()
        for n in LONG:
            self.spec(n); self.write_live(n, idle_events(n, self.sleeper.pid, now - 900, repo=str(self.env.repo)))
        board = [{"name": f"done-{i}", "title": f"finished item {i}", "status": "merged", "project": "P"} for i in range(25)]
        board += [{"name": "rej", "title": "rejected item", "status": "rejected", "project": "P"},
                  {"name": "wip", "title": "item under review", "status": "review", "project": "P"}]
        (self.env.tmp / "b.json").write_text(json.dumps(board))
        ready = {"name": "q-ready", "repo": str(self.env.repo), "args": ["--owned", "calc.py", "--check", "true", "--brief", "x"],
                 "env": {}, "requires": []}
        blocked = dict(ready, name="q-blocked", requires=[str(self.env.tmp / "not-there-yet")])
        (self.q / "q-ready.json").write_text(json.dumps(ready)); (self.q / "q-blocked.json").write_text(json.dumps(blocked))

    def view(self, b, w, h):
        b.cmd("Emulation.setDeviceMetricsOverride", session=True, width=w, height=h, deviceScaleFactor=1, mobile=w < 600)
        time.sleep(2)

    def test_wall_names_not_clipped_and_flags_everywhere(self):
        b = self.page(); self.view(b, 1600, 900)
        # every running stream is on the wall at once: run1 and the 5 LONG runs make 6 panes, and none stays a tile
        b.wait("document.querySelectorAll('.pane').length === 6")
        self.assertEqual(sorted(b.js("[...document.querySelectorAll('.pane')].map(p => p.dataset.n)")), sorted(["run1"] + LONG))
        self.assertEqual(b.js("document.querySelectorAll('.tile').length"), 0)
        rects = b.js("[...document.querySelectorAll('.pane')].map(p => { const r = p.getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; })")
        self.assertTrue(all(w >= 360 for _, _, w, _ in rects), rects)
        self.assertLessEqual(max(t + h for _, t, _, h in rects), 900 + 1, "all six fit on one 1600x900 screen")
        clipped = b.js("[...document.querySelectorAll('.pane')].filter(p => { const n = p.querySelector('.pn');"
                       " return !n || n.textContent.trim() !== p.dataset.n || n.scrollWidth > n.clientWidth + 1; }).map(p => p.dataset.n)")
        self.assertEqual(clipped, [], "pane headers must show the full run name")
        b.wait("[...document.querySelectorAll('.pane')].every(p => p.querySelector('.flag'))")
        self.assertIn("idle:", b.js("document.querySelector('.pane .flag').textContent"))
        self.assertEqual(b.console_errors(), [])

    def test_board_folds_finished_and_runs_above_fold(self):
        b = self.page()
        for w, h in ((1600, 900), (390, 844)):
            self.view(b, w, h)
            b.wait("document.querySelector('details.board-done')")
            self.assertFalse(b.js("document.querySelector('details.board-done').open"))
            self.assertIn("26", b.js("document.querySelector('details.board-done summary').textContent"))
            self.assertTrue(b.js("document.querySelector('#board').textContent.includes('item under review')"))
            top = b.js("document.querySelector('.run').getBoundingClientRect().top")
            self.assertLess(top, h - 40, f"first run must be on the first screen at {w}x{h} (top={top})")

    def test_queue_listed(self):
        b = self.page()
        b.wait("document.querySelectorAll('#queue .q').length === 2", timeout=12)
        txt = {n: b.js(f"document.querySelector('#queue .q[data-n=\"{n}\"]').textContent") for n in ("q-ready", "q-blocked")}
        self.assertIn("queued", txt["q-ready"]); self.assertIn("waiting", txt["q-blocked"])
        self.assertEqual(b.js("document.querySelectorAll('#queue .q[data-n=\"run1\"], #queue .q[data-n=\"fail1\"]').length"), 0)
        (self.q / "q-ready.json").unlink()
        b.wait("document.querySelectorAll('#queue .q').length === 1", timeout=12)

    def test_hint_placeholder_and_ctrl_enter(self):
        b = self.page(); self.view(b, 1600, 900)
        p = self.pin(b, "run1")
        b.wait(f"document.querySelector('{p} button[data-act=hint]')")
        b.js(f"document.querySelector('{p} button[data-act=hint]').click()")
        b.wait(f"document.querySelector('{p} .actform textarea')")
        self.assertTrue(b.js(f"document.querySelector('{p} .actform textarea').placeholder.trim().length > 0"))
        b.js(f"(() => {{ const t = document.querySelector('{p} .actform textarea'); t.value = 'keyboard hint';"
             " t.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', ctrlKey: true, bubbles: true})); })()")
        b.wait(f"document.querySelector('{p} .act-msg.ok')")
        self.assertIn("keyboard hint", (self.env.gh / "hints" / "run1.md").read_text())

    def test_color_scheme_follows_theme(self):
        b = self.page()
        b.cmd("Emulation.setEmulatedMedia", session=True, features=[{"name": "prefers-color-scheme", "value": "dark"}])
        time.sleep(0.3)
        self.assertIn("dark", b.js("getComputedStyle(document.documentElement).colorScheme"))
        b.cmd("Emulation.setEmulatedMedia", session=True, features=[{"name": "prefers-color-scheme", "value": "light"}])
        time.sleep(0.3)
        self.assertNotIn("dark", b.js("getComputedStyle(document.documentElement).colorScheme"))
        b.js("document.documentElement.dataset.theme = 'dark'"); time.sleep(0.3)
        self.assertIn("dark", b.js("getComputedStyle(document.documentElement).colorScheme"))

    def test_wall_panes_start_from_the_tail(self):
        # 12 panes that opened at once each pulled up to 2 MB of history and froze the browser. Now the panes load the tail first.
        t0 = time.time() - 600
        evs = idle_events("big1", self.sleeper.pid, t0, repo=str(self.env.repo))
        evs += [{"t": t0 + 300 + i, "type": "delta", "kind": "reasoning", "text": f"thought {i} " + "x" * 400} for i in range(2000)]
        self.spec("big1"); self.write_live("big1", evs)
        size = (self.live / "big1.jsonl").stat().st_size
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/events?name=big1&from=-5000", timeout=20) as r:
            d = json.loads(r.read())
        self.assertGreater(d["from"], size - 5000 - 1); self.assertEqual(d["next"], size)
        self.assertEqual(d["events"][-1]["text"].split()[1], "1999")
        self.assertTrue(all(e.get("type") == "delta" for e in d["events"]), "starts on a line boundary: whole events only")
        b = self.page(); self.view(b, 1600, 900)
        p = '.pane[data-n="big1"]'
        b.wait(f"document.querySelector('{p} .earlier button')")
        self.assertFalse(b.js(f"!!document.querySelector('{p} .head')"), "the start card is not loaded yet")
        self.assertLess(b.js(f"document.querySelector('{p} .pb').textContent.length"), 400_000)
        b.js(f"document.querySelector('{p} .earlier button').click()")
        b.wait(f"document.querySelector('{p} .head')", timeout=30)
        b.wait(f"document.querySelector('{p} .pb').textContent.includes('thought 1999')", timeout=30)
        self.assertEqual(b.js(f"document.querySelector('{p} .pb').textContent.split('thought 1999 ').length - 1"), 1,
                         "each event rendered once")

    def test_running_run_is_not_shown_as_failed(self):
        # a run must not look failed before it ends. The intermediate check result of a running run is
        # progress, not a verdict. Red is for a run that ENDED without a pass (and for real errors such as a rejected edit).
        now = time.time()
        with open(self.live / "run1.jsonl", "a") as f:
            f.write(json.dumps({"t": now - 5, "type": "baseline", "ok": False, "out": "FAIL add"}) + "\n")
            f.write(json.dumps({"t": now - 4, "type": "tool", "name": "run_check", "args": {}, "result": "FAIL: 2 checks failing\nFAIL add"}) + "\n")
            f.write(json.dumps({"t": now - 3, "type": "tool", "name": "finish", "args": {}, "result": "Not done: the check still FAILS."}) + "\n")
        b = self.page(); self.view(b, 1600, 900)
        b.wait("document.querySelector('.run[data-n=\"run1\"]').textContent.includes('not passing yet')")
        self.assertEqual(b.js("document.querySelectorAll('.run[data-n=\"run1\"] .res-fail').length"), 0)
        p = self.pin(b, "run1")
        b.wait(f"document.querySelectorAll('{p} .tool').length >= 3")
        self.assertEqual(b.js(f"document.querySelectorAll('{p} .res-fail').length"), 0, "no red verdict while the run works")
        self.assertIn("as required", b.js(f"document.querySelector('{p}').textContent"))


del Page   # run only the polish tests from this module


if __name__ == "__main__":
    import unittest
    unittest.main()
