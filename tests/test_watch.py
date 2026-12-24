"""Watch page server and health monitor, tested against fixture event logs.
"""
import json, os, pathlib, shlex, socket, subprocess, sys, tempfile, time, unittest, urllib.request, urllib.error
from tests.harness.fixture import ROOT, PY


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def events_ended(name, pid):
    t = time.time() - 60
    return [{"t": t, "type": "start", "name": name, "repo": "/r", "owned": "calc.py", "check": "c", "pid": pid, "max_turns": 9, "max_min": 9},
            {"t": t + 1, "type": "turn", "n": 1, "elapsed_min": 0.0},
            {"t": t + 2, "type": "usage", "prompt": 100, "completion": 20, "secs": 1},
            {"t": t + 3, "type": "tool", "name": "replace_in_file", "args": {}, "result": "ok: replaced 1 occurrence"},
            {"t": t + 4, "type": "turn", "n": 2, "elapsed_min": 0.1},
            {"t": t + 5, "type": "tool", "name": "finish", "args": {}, "result": "Verified: the check passes. Done."},
            {"t": t + 6, "type": "end", "status": "pass", "minutes": 0.1, "diffstat": [" 1 file changed"], "branch": "turngreen/" + name}]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="turngreen-test-"))
        self.home = self.tmp / "home"; self.gh = self.home / ".turngreen"; (self.gh / "live").mkdir(parents=True)
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            p.kill(); p.wait()
            if p.stderr:
                p.stderr.close()

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items() if not k.startswith("TURNGREEN_")}
        e.update(HOME=str(self.home), TURNGREEN_HOME=str(self.gh), PYTHONPATH=str(ROOT), PATH=os.environ["PATH"])
        e.update({k: str(v) for k, v in extra.items()})
        return e

    def write_live(self, name, evs):
        (self.gh / "live" / f"{name}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in evs))


class Watch(Base):
    def start(self, **extra):
        cmd = shlex.split(os.environ.get("TURNGREEN_WATCH_CMD", f"{PY} -m turngreen.watch"))
        self.port = free_port()
        self.procs.append(subprocess.Popen(cmd + ["--port", str(self.port)], cwd=str(ROOT), env=self.env(**extra),
                                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE))
        for _ in range(100):
            try:
                return self.get("/api/tasks")
            except (urllib.error.URLError, ConnectionError):
                time.sleep(0.1)
        raise AssertionError("watch server did not start: " + self.procs[-1].stderr.read().decode()[-1500:])

    def get(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=20) as r:
            body = r.read()
            return json.loads(body) if r.headers.get("Content-Type", "").startswith("application/json") else body.decode()

    def test_tasks_summary(self):
        dead = subprocess.Popen([PY, "-c", "pass"]); dead.wait()
        self.write_live("done1", events_ended("done1", dead.pid))
        self.write_live("live1", events_ended("live1", os.getpid())[:4])      # no end, pid alive: running
        self.write_live("gone1", events_ended("gone1", dead.pid)[:4])         # no end, pid dead: stopped
        d = self.start()
        for k in ("tasks", "board", "gpu", "now", "ui"):
            self.assertIn(k, d)
        t = {x["name"]: x for x in d["tasks"]}
        self.assertEqual((t["done1"]["status"], t["done1"]["turns"], t["done1"]["edits"], t["done1"]["checks"], t["done1"]["last_check"],
                          t["done1"]["tokens"], t["done1"]["branch"]), ("pass", 2, 1, 1, "pass", 20, "turngreen/done1"))
        self.assertEqual(t["live1"]["status"], "running")
        self.assertEqual(t["gone1"]["status"], "stopped")

    def test_events_incremental(self):
        self.write_live("e1", events_ended("e1", 1))
        self.start()
        d = self.get("/api/events?name=e1&from=0")
        self.assertEqual(len(d["events"]), 7)
        self.assertEqual(self.get(f"/api/events?name=e1&from={d['next']}")["events"], [])
        with open(self.gh / "live" / "e1.jsonl", "a") as f:
            f.write(json.dumps({"t": 1, "type": "status", "text": "x"}) + "\n" + '{"t": 2, "type": "par')   # partial line held back
        d2 = self.get(f"/api/events?name=e1&from={d['next']}")
        self.assertEqual([e["type"] for e in d2["events"]], ["status"])

    def test_unknown_and_traversal_404(self):
        (self.gh / "secret.jsonl").write_text('{"t": 1, "type": "secret"}\n')   # exists just outside live/ and must stay unreachable
        self.start()
        for q in ("nope", "..%2Fsecret", "..%2F..%2Fetc%2Fpasswd"):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self.get(f"/api/events?name={q}&from=0")
            self.assertEqual(cm.exception.code, 404)

    def test_page_served(self):
        self.start()
        self.assertIn("<html", self.get("/").lower())
    def test_board_from_config_and_title(self):
        b = self.tmp / "board.json"; b.write_text(json.dumps([{"name": "x", "state": "review"}]))
        d = self.start(TURNGREEN_BOARD=b)
        self.assertEqual(d["board"], [{"name": "x", "state": "review"}])
        self.assertIn("<title>Turngreen", self.get("/"))

    def test_bad_board_items_do_not_break_the_dashboard(self):
        board = self.tmp / "board.json"
        board.write_text('[null, {"name": "ok"}]')
        self.assertEqual(self.start(TURNGREEN_BOARD=board)["board"], [{"name": "ok"}])


class Health(Base):
    def health(self, **extra):
        cmd = shlex.split(os.environ.get("TURNGREEN_HEALTH_CMD", f"{PY} -m turngreen.health"))
        return subprocess.run(cmd, cwd=str(ROOT), env=self.env(**extra), capture_output=True, text=True, timeout=60)

    def fake_run(self, name, runner="worker"):
        p = subprocess.Popen([PY, "-c", "import time; time.sleep(60)", runner, "--name", name, "--x"]); self.procs.append(p); return p

    def idle_events(self, name, pid):
        t = time.time() - 600
        evs = [{"t": t, "type": "start", "name": name, "pid": pid}]
        evs += [{"t": t + i, "type": "turn", "n": i} for i in range(1, 131)]
        evs += [{"t": t + 200, "type": "tool", "name": "replace_in_file", "result": "ok: replaced"}]
        return evs

    def test_idle_flag_once(self):
        p = self.fake_run("idle1"); self.write_live("idle1", self.idle_events("idle1", p.pid))
        r = self.health()
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("idle1: idle: 130 turns, 1 edits", r.stdout)
        r2 = self.health()
        self.assertEqual((r2.returncode, r2.stdout.strip()), (0, ""), "a flag is reported once")

    def test_not_running_ignored(self):
        self.write_live("dead1", self.idle_events("dead1", 1))
        r = self.health()
        self.assertEqual((r.returncode, r.stdout.strip()), (0, ""))

    def test_partial_log_does_not_stop_health_checks(self):
        p = self.fake_run("idle")
        self.write_live("idle", self.idle_events("idle", p.pid))
        with (self.gh / "live/idle.jsonl").open("a") as f:
            f.write('{"type": "turn",')
        r = self.health()
        self.assertIn("idle: idle", r.stdout, r.stderr)

    def test_health_before_first_launch(self):
        fresh = self.tmp / "fresh"
        r = self.health(TURNGREEN_HOME=fresh)
        self.assertEqual(r.returncode, 0, r.stderr)
    def test_new_worker_name_counts(self):
        p = self.fake_run("idle2", runner="turngreen.worker"); self.write_live("idle2", self.idle_events("idle2", p.pid))
        r = self.health()
        self.assertIn("idle2: idle", r.stdout)



class ServerStart(unittest.TestCase):
    def test_no_reverse_dns_at_start(self):
        # HTTPServer.server_bind calls socket.getfqdn(). On macOS runners that lookup stalled server starts past 30 s
        import socket
        from unittest import mock
        from http.server import BaseHTTPRequestHandler
        from turngreen.watch.server import Server
        with mock.patch.object(socket, "getfqdn", side_effect=AssertionError("reverse DNS lookup at start")):
            s = Server(("127.0.0.1", 0), BaseHTTPRequestHandler)
        try:
            self.assertEqual(s.server_name, "127.0.0.1")
        finally:
            s.server_close()


if __name__ == "__main__":
    unittest.main()
