"""The watch page shows health flags inline. The person who watches can act on a run (hint, cancel, retry with feedback, diff).

Three layers:
  - turngreen.health.flags(events, now): the health rules as a pure function (the CLI still prints one line for each new flag).
  - /api/tasks: every RUNNING task has "flags" (finished tasks have []). The payload also has "model" from the config.
  - the page itself, driven in a hidden headless Chromium (tests/harness/cdp.py). The tests skip when none is installed.

Page contract (stable hooks that the tests use):
  .run[data-n=NAME] .flag          one element for each health flag of that run. The text is the flag ("idle: 130 turns, 0 edits")
  #engine                          shows the configured model name
  .pane[data-n=NAME]               the pane of a run (click .run[data-n=NAME] to pin it)
  .pane button[data-act=hint|cancel|retry|diff]
                                   running run: hint and cancel are shown, retry and diff are hidden. Finished run: retry and diff are shown,
                                   hint and cancel are hidden ("hidden" means not rendered, or offsetParent === null)
  hint / retry                     open a form in the pane: .actform textarea and button[data-act=send]. Send POSTs JSON to
                                   /v1/jobs/NAME/hint {"text"} or /v1/jobs/NAME/retry {"feedback"}. The form stays through the
                                   page's periodic refresh (the typed text is not wiped)
  cancel                           the first click turns the button into a confirmation (its text contains "Confirm"). The second
                                   click POSTs /v1/jobs/NAME/cancel. The page never uses window.confirm, alert or prompt.
  .pane .act-msg                   result of the last action: class "ok" on success (retry names the new job), class "err" plus
                                   the server's error text on failure
  diff                             shows the job's diff (GET /v1/jobs/NAME/diff) in .pane pre.diffview
"""
import json, os, pathlib, signal, socket, subprocess, time, unittest, urllib.request
from tests.harness.fixture import Env, ROOT, PY, git

MODEL = "test-model-7b"


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def idle_events(name, pid, t0, turns=130, edits=0, repo="/r"):
    evs = [{"t": t0, "type": "start", "name": name, "repo": repo, "owned": "calc.py", "check": "c", "pid": pid,
            "max_turns": 300, "max_min": 300}]
    evs += [{"t": t0 + i, "type": "turn", "n": i, "elapsed_min": 0} for i in range(1, turns + 1)]
    evs += [{"t": t0 + 200 + i, "type": "tool", "name": "replace_in_file", "args": {}, "result": "ok: replaced"} for i in range(edits)]
    return evs


def check(t, result):
    return {"t": t, "type": "tool", "name": "run_check", "args": {}, "result": result}


class Flags(unittest.TestCase):
    def setUp(self):
        from turngreen.health import flags
        self.flags = flags
        self.now = time.time()

    def test_idle(self):
        fl = self.flags(idle_events("a", 1, self.now - 600), self.now)
        self.assertEqual(fl, ["idle: 130 turns, 0 edits"])
        self.assertEqual(self.flags(idle_events("a", 1, self.now - 600, edits=5), self.now), [])
        self.assertEqual(self.flags(idle_events("a", 1, self.now - 600, turns=119), self.now), [])

    def test_long(self):
        fl = self.flags(idle_events("a", 1, self.now - 200 * 60 - 20, turns=3, edits=9), self.now)
        self.assertEqual(fl, ["long: running 200 min"])

    def test_bad(self):
        evs = idle_events("a", 1, self.now - 600, turns=3, edits=9)
        evs += [check(self.now - 100, "FAIL: TIMED OUT after 600 s"), check(self.now - 50, "FAIL regress:mul ...")]
        fl = self.flags(evs, self.now)
        self.assertEqual(len(fl), 1, fl)
        self.assertTrue(fl[0].startswith("bad: last 2 checks "), fl)
        self.assertIn("TIMED OUT", fl[0]); self.assertIn("regress:mul", fl[0])
        evs[-1] = check(self.now - 50, "FAIL add")
        self.assertEqual(self.flags(evs, self.now), [])

    def test_flat(self):
        t0 = self.now - 90 * 60
        evs = idle_events("a", 1, t0, turns=3, edits=9)
        evs += [check(t0 + 60, "FAIL target: 3 of 10"), check(self.now - 30 * 60, "FAIL target: 3 of 10"),
                check(self.now - 20 * 60, "FAIL target: 3 of 10"), check(self.now - 60, "FAIL target: 3 of 10")]
        self.assertEqual(self.flags(evs, self.now), ["flat: target numbers unchanged for 45 min"])
        evs[-1] = check(self.now - 60, "FAIL target: 7 of 10")
        self.assertEqual(self.flags(evs, self.now), [])
        evs[-2] = check(self.now - 20 * 60, "FAIL target: 7 of 10")
        evs[-1] = check(self.now - 60, "FAIL target: 3 of 10")
        self.assertEqual(self.flags(evs, self.now), [], "the target changed within the window")

    def test_flat_requires_measured_progress(self):
        evs = idle_events("a", 1, self.now - 90 * 60, turns=2)
        evs += [check(self.now - i * 60, "FAIL no measurement") for i in (60, 20, 10, 5)]
        self.assertEqual(self.flags(evs, self.now), [])

    def test_skipped_checks_ignored(self):
        evs = idle_events("a", 1, self.now - 600, turns=3, edits=9)
        evs += [check(self.now - 100, "FAIL: TIMED OUT"), check(self.now - 50, "NOT RUN: TIMED OUT")]
        self.assertEqual(self.flags(evs, self.now), [], "NOT RUN results are not finished checks")


class Page(unittest.TestCase):
    """A fixture home with: run1 RUNNING (idle, so flagged), fail1 finished FAIL (spec and brief), pass1 finished PASS (branch with a
    commit), orphan1 finished FAIL known only by an empty cancelled marker (retry gives the error 'no spec found')."""

    def __init_subclass__(cls, **kw):
        # subclasses reuse this fixture, not its tests: an inherited test would run again for every subclass
        super().__init_subclass__(**kw)
        for n in [n for n in vars(Page) if n.startswith("test_") and n not in vars(cls)]:
            setattr(cls, n, None)

    def setUp(self):
        self.env = Env(); self.q = self.env.tmp / "queue"; (self.q / "launched").mkdir(parents=True)
        self.live = self.env.gh / "live"; self.live.mkdir(parents=True)
        self.procs = []; self.browser = None
        now = time.time()
        sleeper = subprocess.Popen([PY, "-c", "import time; time.sleep(120)", "--name", "run1"], start_new_session=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(sleeper); self.sleeper = sleeper
        self.spec("run1"); self.write_live("run1", idle_events("run1", sleeper.pid, now - 600, repo=str(self.env.repo)))
        self.spec("fail1"); self.write_live("fail1", self.ended("fail1", "fail", now))
        self.spec("pass1"); self.write_live("pass1", self.ended("pass1", "pass", now))
        r = self.env.repo
        git(r, "checkout", "-qb", "turngreen/pass1"); (r / "calc.py").write_text((r / "calc.py").read_text().replace("a - b", "a + b"))
        git(r, "commit", "-qam", "turngreen: pass1"); git(r, "checkout", "-q", "master")
        (self.env.gh / "cancelled").mkdir(parents=True); (self.env.gh / "cancelled" / "orphan1").write_text("")
        self.write_live("orphan1", self.ended("orphan1", "fail", now))
        self.start()

    def tearDown(self):
        if self.browser:
            self.browser.close()
        for p in self.procs:
            try:
                os.killpg(p.pid, signal.SIGKILL) if p is self.sleeper else p.kill()
            except Exception:
                pass
            p.wait()
            if p.stderr:
                p.stderr.close()
        self.env.cleanup()

    def spec(self, name):
        brief = self.env.tmp / f"{name}.brief.md"; brief.write_text(f"Fix add() ({name}).")
        s = {"name": name, "repo": str(self.env.repo),
             "args": ["--owned", "calc.py", "--check", f"{PY} check_add.py", "--brief-file", str(brief)], "env": {}, "requires": []}
        (self.q / "launched" / f"{name}.json").write_text(json.dumps(s))

    def ended(self, name, status, now):
        dead = subprocess.Popen([PY, "-c", "pass"]); dead.wait()
        return [{"t": now - 300, "type": "start", "name": name, "repo": str(self.env.repo), "owned": "calc.py", "check": "c",
                 "pid": dead.pid, "max_turns": 9, "max_min": 9},
                {"t": now - 299, "type": "turn", "n": 1, "elapsed_min": 0},
                {"t": now - 290, "type": "end", "status": status, "turns": 1, "minutes": 0.2, "completion_tokens": 10,
                 "diffstat": [], "branch": f"turngreen/{name}"}]

    def write_live(self, name, evs):
        (self.live / f"{name}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in evs))

    def start(self):
        self.port = free_port()
        e = self.env.env("http://127.0.0.1:9", TURNGREEN_QUEUE=self.q, TURNGREEN_MODEL=MODEL, TURNGREEN_BOARD=self.env.tmp / "b.json",
                         TURNGREEN_ENGINE_CONTAINER="no-such-container-turngreen-test")
        p = subprocess.Popen([PY, "-m", "turngreen.watch", "--port", str(self.port)], cwd=str(ROOT), env=e,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.procs.append(p)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close(); return
            except OSError:
                time.sleep(0.1)
        self.fail("watch server did not start")

    def tasks(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/tasks", timeout=20) as r:
            return json.loads(r.read())

    # -- API --
    def test_api_flags_and_model(self):
        d = self.tasks()
        self.assertEqual(d.get("model"), MODEL)
        t = {x["name"]: x for x in d["tasks"]}
        self.assertEqual(t["run1"]["status"], "running")
        self.assertEqual(t["run1"].get("flags"), ["idle: 130 turns, 0 edits"])
        for n in ("fail1", "pass1", "orphan1"):
            self.assertEqual(t[n].get("flags"), [], n)

    def test_malformed_events_do_not_break_task_list(self):
        with open(self.live / "run1.jsonl", "a") as f:
            f.write(json.dumps({"type": "tool", "result": "no name, no t"}) + "\n")
        t = {x["name"]: x for x in self.tasks()["tasks"]}
        self.assertEqual(t["run1"]["status"], "running")
        self.assertEqual(t["run1"]["flags"], ["idle: 130 turns, 0 edits"], "the bad event is skipped, the flags survive")
        self.assertEqual(t["fail1"]["status"], "fail")

    # -- page --
    def page(self):
        from tests.harness.cdp import Browser
        self.browser = b = Browser()
        # the key comes from the link that `turngreen watch` prints, as a user opens it; the page itself never holds it
        b.open(f"http://127.0.0.1:{self.port}/#key=" + (self.env.gh / "api_token").read_text().strip())
        b.wait("document.querySelector('.run[data-n=\"run1\"]')")
        return b

    def pin(self, b, name):
        b.js(f"document.querySelector('.run[data-n=\"{name}\"]').click()")
        b.wait(f"document.querySelector('.pane[data-n=\"{name}\"]')")
        return f".pane[data-n=\"{name}\"]"

    def shown(self, b, sel):
        return b.js(f"(() => {{ const e = document.querySelector('{sel}'); return !!e && e.offsetParent !== null; }})()")

    def no_dialogs(self, b):
        b.js("window.alert = window.confirm = window.prompt = () => { window.__dialog = true; return true; }")

    def test_flags_and_model_shown(self):
        b = self.page()
        b.wait("document.querySelector('.run[data-n=\"run1\"] .flag')")
        self.assertEqual(b.js("[...document.querySelectorAll('.run[data-n=\"run1\"] .flag')].map(e => e.textContent.trim())"),
                         ["idle: 130 turns, 0 edits"])
        self.assertEqual(b.js("document.querySelectorAll('.run[data-n=\"fail1\"] .flag').length"), 0)
        b.wait(f"document.querySelector('#engine').textContent.includes('{MODEL}')")
        self.assertEqual(b.console_errors(), [])

    def test_already_passes_and_commit_errors_on_the_page(self):
        now = time.time()
        done = self.ended("baseline", "already_passes", now)
        done[-1].update(cleanup="removed", artifacts="reports/one")
        self.write_live("baseline", done)
        fail = self.ended("fail1", "fail", now)
        fail[-1].update(commit_error="could not save <edits>")
        self.write_live("fail1", fail)
        b = self.page()
        pane = self.pin(b, "baseline")
        b.wait(f"document.querySelector('{pane} .end')")
        text = b.js(f"document.querySelector('{pane} .end').textContent")
        self.assertIn("already passes", text.lower())
        self.assertIn("reports/one", text)
        pane = self.pin(b, "fail1")
        b.wait(f"document.querySelector('{pane} .end')")
        self.assertIn("could not save <edits>", b.js(f"document.querySelector('{pane} .end').textContent"))

    def test_buttons_follow_status(self):
        b = self.page()
        p = self.pin(b, "run1")
        b.wait(f"document.querySelector('{p} button[data-act=hint]')")
        self.assertFalse(self.shown(b, f"{p} .actform"), "the action form stays hidden until hint/retry is clicked")
        self.assertTrue(self.shown(b, f"{p} button[data-act=hint]")); self.assertTrue(self.shown(b, f"{p} button[data-act=cancel]"))
        self.assertFalse(self.shown(b, f"{p} button[data-act=retry]")); self.assertFalse(self.shown(b, f"{p} button[data-act=diff]"))
        p = self.pin(b, "fail1")
        b.wait(f"document.querySelector('{p} button[data-act=retry]')")
        self.assertTrue(self.shown(b, f"{p} button[data-act=retry]")); self.assertTrue(self.shown(b, f"{p} button[data-act=diff]"))
        self.assertFalse(self.shown(b, f"{p} button[data-act=hint]")); self.assertFalse(self.shown(b, f"{p} button[data-act=cancel]"))

    def test_hint_survives_refresh_and_is_delivered(self):
        b = self.page(); self.no_dialogs(b)
        p = self.pin(b, "run1")
        b.wait(f"document.querySelector('{p} button[data-act=hint]')")
        b.js(f"document.querySelector('{p} button[data-act=hint]').click()")
        b.wait(f"document.querySelector('{p} .actform textarea')")
        b.js(f"document.querySelector('{p} .actform textarea').value = 'Use the helper in calc.py, line 2.'")
        time.sleep(3.5)   # two or more page refreshes
        self.assertEqual(b.js(f"document.querySelector('{p} .actform textarea')?.value"), "Use the helper in calc.py, line 2.",
                         "the periodic refresh must not wipe a half-typed hint")
        b.js(f"document.querySelector('{p} .actform button[data-act=send]').click()")
        b.wait(f"document.querySelector('{p} .act-msg.ok')")
        self.assertFalse(self.shown(b, f"{p} .actform"), "a sent hint closes the form")
        f = self.env.gh / "hints" / "run1.md"
        self.assertTrue(f.exists()); self.assertIn("Use the helper in calc.py, line 2.", f.read_text())
        self.assertFalse(b.js("!!window.__dialog")); self.assertEqual(b.console_errors(), [])

    def test_cancel_needs_confirmation(self):
        b = self.page(); self.no_dialogs(b)
        p = self.pin(b, "run1")
        b.wait(f"document.querySelector('{p} button[data-act=cancel]')")
        b.js(f"document.querySelector('{p} button[data-act=cancel]').click()")
        b.wait(f"document.querySelector('{p} button[data-act=cancel]').textContent.includes('Confirm')")
        time.sleep(0.5)
        self.assertIsNone(self.sleeper.poll(), "one click must not cancel")
        self.assertFalse((self.env.gh / "cancelled" / "run1").exists())
        b.js(f"document.querySelector('{p} button[data-act=cancel]').click()")
        b.wait(f"document.querySelector('{p} .act-msg.ok')", timeout=20)
        self.assertTrue((self.env.gh / "cancelled" / "run1").exists())
        self.sleeper.wait(10)
        self.assertFalse(b.js("!!window.__dialog"))

    def test_retry_with_feedback(self):
        b = self.page(); self.no_dialogs(b)
        p = self.pin(b, "fail1")
        b.wait(f"document.querySelector('{p} button[data-act=retry]')")
        b.js(f"document.querySelector('{p} button[data-act=retry]').click()")
        b.wait(f"document.querySelector('{p} .actform textarea')")
        b.js(f"document.querySelector('{p} .actform textarea').value = 'You edited the wrong function.'")
        b.js(f"document.querySelector('{p} .actform button[data-act=send]').click()")
        b.wait(f"document.querySelector('{p} .act-msg.ok')")
        self.assertIn("fail1-r2", b.js(f"document.querySelector('{p} .act-msg').textContent"))
        spec = json.loads((self.q / "fail1-r2.json").read_text())
        brief = spec["args"][spec["args"].index("--brief-file") + 1]
        self.assertIn("You edited the wrong function.", pathlib.Path(brief).read_text())

    def test_server_error_shown(self):
        b = self.page()
        p = self.pin(b, "orphan1")
        b.wait(f"document.querySelector('{p} button[data-act=retry]')")
        b.js(f"document.querySelector('{p} button[data-act=retry]').click()")
        b.wait(f"document.querySelector('{p} .actform textarea')")
        b.js(f"document.querySelector('{p} .actform textarea').value = 'again'")
        b.js(f"document.querySelector('{p} .actform button[data-act=send]').click()")
        b.wait(f"document.querySelector('{p} .act-msg.err')")
        self.assertIn("no spec found", b.js(f"document.querySelector('{p} .act-msg').textContent"))

    def test_diff_shown(self):
        b = self.page()
        p = self.pin(b, "pass1")
        b.wait(f"document.querySelector('{p} button[data-act=diff]')")
        b.js(f"document.querySelector('{p} button[data-act=diff]').click()")
        b.wait(f"document.querySelector('{p} pre.diffview')")
        txt = b.js(f"document.querySelector('{p} pre.diffview').textContent")
        self.assertIn("-    return a - b", txt); self.assertIn("+    return a + b", txt)


if __name__ == "__main__":
    unittest.main()
