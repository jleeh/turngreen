"""The API side of the security model (the sandbox side is in tests/test_sandbox.py):
  Host        a request must name an allowed host (421 if not), so a DNS-rebinding page cannot read runs, briefs, logs and diffs
  address     the server listens on loopback by default. --host opts in to more
  writes      need X-Turngreen-Token from <home>/api_token, because a sandboxed command can share the network
  job env     an allow-list in delegate and in the dispatcher (never LD_PRELOAD, PYTHONPATH, TURNGREEN_BWRAP...)
  page        escapes every value, quotes included, because the model chooses the tool arguments
  cancel      signals only the worker process of that job, not any pid that a log names
  /v1/wait    a cap on concurrent requests, 503 beyond it
"""
import json, os, signal, socket, subprocess, time, unittest, urllib.error, urllib.request
from tests.harness.fixture import PY
from tests.test_api import Base, Http
from tests.test_ui import Page


class Api(Http):
    def test_private_token_is_stable_and_refuses_indirect_files(self):
        from unittest import mock
        from turngreen.watch import server
        with mock.patch.object(server.CFG, "home", self.env.gh):
            token = server.api_token()
            self.assertEqual(server.api_token(), token)
            path = self.env.gh / "api_token"
            other = self.env.tmp / "other"
            path.rename(other)
            path.symlink_to(other)
            with self.assertRaises(OSError):
                server.api_token()
            path.unlink()
            path.hardlink_to(other)
            with self.assertRaises(PermissionError):
                server.api_token()
            self.assertEqual(other.read_text(), token)

    def test_write_headers_must_be_unambiguous(self):
        from email.message import Message
        from unittest import mock
        from turngreen.watch import server
        h = object.__new__(server.H)
        h.server = mock.Mock(server_port=80, token="fixture")
        h.send = mock.Mock()
        h.client_address = ("127.0.0.1", 1)
        headers = {"Host": "localhost", "Origin": "http://localhost", "Content-Type": "application/json",
                   "Content-Length": "2", "X-Turngreen-Token": "fixture"}
        h.headers = Message()
        for name, value in headers.items():
            h.headers[name] = value
        self.assertTrue(h._host_ok() and h._write_ok())
        for name, value in headers.items():
            h.headers[name] = value
            self.assertFalse(h._host_ok() and h._write_ok(), name)
            del h.headers[name]
            h.headers[name] = value
        with mock.patch.object(server, "EXTRA_HOSTS", {"preview.example"}):
            h.headers.replace_header("Host", "preview.example")
            del h.headers["Origin"]
            self.assertTrue(h._host_ok())
            self.assertFalse(h._write_ok())

    def test_only_matching_local_origins_can_write(self):
        self.start()
        job = self.job("local")
        headers = {"Origin": f"http://localhost:{self.port}"}
        self.assertEqual(self.req("POST", "/v1/jobs", job, headers)[0], 403)
        self.assertEqual(self.req("POST", "/v1/jobs", job, {"Host": "localhost:invalid"})[0], 421)
        headers["Host"] = f"localhost:{self.port}"
        self.assertEqual(self.req("POST", "/v1/jobs", job, headers)[0], 201)

    def test_replacing_a_short_token_restores_private_mode(self):
        self.env.gh.mkdir(exist_ok=True)
        tok = self.env.gh / "api_token"
        tok.write_text("short")
        tok.chmod(0o644)
        self.start()
        self.assertGreaterEqual(len(tok.read_text()), 32)
        self.assertEqual(tok.stat().st_mode & 0o777, 0o600)

    def raw(self, method, path, headers=None, body=None):
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(r, timeout=20) as f:
                return f.status, f.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_host_header_checked(self):
        self.start()
        for path in ("/", "/api/tasks", "/v1/jobs"):
            self.assertEqual(self.raw("GET", path, {"Host": f"attacker.example:{self.port}"})[0], 421, path)
            self.assertEqual(self.raw("GET", path, {"Host": f"localhost:{self.port}"})[0], 200, path)
        self.assertEqual(self.raw("POST", "/v1/jobs", {"Host": "attacker.example", "Content-Type": "application/json"}, b"{}")[0], 421)

    def test_loopback_only_by_default(self):
        self.start()
        ips = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()
        ip = next((i for i in ips if ":" not in i and not i.startswith("127.")), None)
        if not ip:
            self.skipTest("no non-loopback address")
        with self.assertRaises(OSError):
            socket.create_connection((ip, self.port), 2).close()

    def test_writes_need_the_token(self):
        self.start()
        tok = (self.env.gh / "api_token")
        self.assertTrue(tok.exists()); self.assertEqual(oct(tok.stat().st_mode & 0o777), "0o600")
        body = json.dumps(self.job("tk1")).encode()
        h = {"Content-Type": "application/json"}
        self.assertEqual(self.raw("POST", "/v1/jobs", h, body)[0], 403)
        self.assertEqual(self.raw("POST", "/v1/jobs", dict(h, **{"X-Turngreen-Token": "x" * 43}), body)[0], 403)
        self.assertEqual(self.raw("POST", "/v1/jobs", dict(h, **{"X-Turngreen-Token": tok.read_text().strip()}), body)[0], 201)
        page = self.raw("GET", "/")[1].decode()
        # any local program (a sandboxed command with network access too) can load the page: it must not carry the key
        self.assertNotIn(tok.read_text().strip(), page)

    def test_env_allow_list(self):
        self.start()
        for k in ("TURNGREEN_BWRAP", "LD_PRELOAD", "PYTHONPATH", "GIT_CONFIG_COUNT", "PATH"):
            code, out = self.req("POST", "/v1/jobs", self.job(f"env-{k.lower().replace('_', '-')}", env={k: "/tmp/x"}))
            self.assertEqual(code, 400, (k, out)); self.assertIn("not allowed", out["error"])
        self.assertEqual(self.req("POST", "/v1/jobs", self.job("env-ok", env={"TURNGREEN_MODEL": "m"}))[0], 201)

    def test_dispatcher_drops_disallowed_env(self):
        self.q.mkdir(parents=True, exist_ok=True)
        probe = self.env.tmp / "probe.json"
        spec = {"name": "envd", "repo": str(self.env.repo), "args": [], "requires": [],
                "env": {"LD_PRELOAD": "/nonexistent.so", "TURNGREEN_MODEL": "kept"}}
        (self.q / "envd.json").write_text(json.dumps(spec))
        e = self.e(); e["TURNGREEN_WORKER_CMD"] = f"{PY} -c \"import json, os; json.dump({{k: os.environ.get(k) for k in ('LD_PRELOAD', 'TURNGREEN_MODEL')}}, open('{probe}', 'w'))\""
        subprocess.run([PY, "-m", "turngreen.dispatch", "--once"], env=e, capture_output=True, timeout=60, cwd=str(self.env.repo))
        for _ in range(50):
            if probe.exists() and probe.read_text():
                break
            time.sleep(0.1)
        self.assertEqual(json.loads(probe.read_text()), {"LD_PRELOAD": None, "TURNGREEN_MODEL": "kept"})

    def test_cancel_only_signals_the_jobs_worker(self):
        self.start()
        victim = subprocess.Popen([PY, "-c", "import time; time.sleep(60)"], start_new_session=True)
        self.procs.append(victim)
        (self.q / "launched").mkdir(parents=True, exist_ok=True)
        (self.q / "launched" / "cx1.json").write_text(json.dumps({"name": "cx1", "repo": str(self.env.repo), "args": []}))
        live = self.env.gh / "live"; live.mkdir(parents=True, exist_ok=True)
        (live / "cx1.jsonl").write_text(json.dumps({"t": time.time(), "type": "start", "name": "cx1", "pid": victim.pid}) + "\n")
        self.req("POST", "/v1/jobs/cx1/cancel", {})
        time.sleep(0.5)
        self.assertIsNone(victim.poll(), "a process that is not the job's worker must not be signalled")

    def test_cross_site_requests_refused_and_page_not_framable(self):
        # a page of another site can make the browser send <img src=".../v1/wait?..."> or open /api/stream; browsers mark
        # such requests Sec-Fetch-Site: cross-site
        self.start()
        for path in ("/", "/api/stream", "/v1/wait?names=x&timeout=1", "/v1/jobs"):
            self.assertEqual(self.raw("GET", path, {"Sec-Fetch-Site": "cross-site"})[0], 403, path)
        self.assertEqual(self.raw("POST", "/v1/jobs", {"Sec-Fetch-Site": "cross-site", "Content-Type": "application/json"}, b"{}")[0], 403)
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=20) as f:
            h = f.headers
        self.assertEqual(h["X-Frame-Options"], "DENY"); self.assertIn("frame-ancestors 'none'", h["Content-Security-Policy"])
        self.assertEqual(h["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.raw("GET", "/api/tasks", {"Sec-Fetch-Site": "same-origin"})[0], 200)

    def test_wait_refuses_endless_timeouts(self):
        self.start()
        self.assertEqual(self.req("POST", "/v1/jobs", self.job("wn1", requires=[str(self.env.tmp / "never")]))[0], 201)
        for t in ("nan", "inf", "-1"):
            self.assertEqual(self.req("GET", f"/v1/wait?names=wn1&timeout={t}")[0], 400, t)
        self.assertEqual(self.req("GET", "/v1/wait?timeout=1")[0], 400, "no names")
        self.assertEqual(self.raw("GET", "/api/events?name=wn1&from=abc")[0], 400)

    def test_diff_does_not_follow_symlinks(self):
        self.start()
        secret = self.env.home / ".ssh-key"; secret.write_text("PRIVATE-KEY-7f2c")
        self.assertEqual(self.req("POST", "/v1/jobs", self.job("sl1", requires=[str(self.env.tmp / "never")]))[0], 201)
        wt = self.env.gh / "wt" / "sl1"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "turngreen/sl1", str(wt)], cwd=self.env.repo, check=True)
        (wt / "leak").symlink_to(secret)
        code, out = self.req("GET", "/v1/jobs/sl1/diff")
        self.assertEqual(code, 200, out)
        self.assertNotIn("PRIVATE-KEY-7f2c", out["diff"])
        self.assertIn("leak", out["diff"])

    def test_wait_is_capped(self):
        self.start()
        self.assertEqual(self.req("POST", "/v1/jobs", self.job("wt1", requires=[str(self.env.tmp / "never")]))[0], 201)
        import threading
        codes = []
        ts = [threading.Thread(target=lambda: codes.append(self.req("GET", "/v1/wait?names=wt1&timeout=4", timeout=30)[0])) for _ in range(12)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(codes.count(503), 4, codes); self.assertEqual(codes.count(408), 8, codes)


class PageXss(Page):
    def test_no_script_from_names_board_or_tool_args(self):
        evil = '"><img src=x onerror="window.__pwn=1">'
        (self.env.tmp / "b.json").write_text(json.dumps([{"name": "x", "title": evil, "status": evil, "project": evil, "note": evil}]))
        (self.live / f'bad{evil[:2]}x.jsonl').write_text('{"t": 1, "type": "start", "pid": 1}\n')
        with open(self.live / "run1.jsonl", "a") as f:
            f.write(json.dumps({"t": time.time(), "type": "tool", "name": "read_file",
                                "args": {"path": "a.py", "start_line": evil, "end_line": evil}, "result": "x"}) + "\n")
        b = self.page()
        self.pin(b, "run1")
        time.sleep(3)
        self.assertFalse(b.js("!!window.__pwn"), "injected markup ran")
        self.assertEqual(b.js("document.querySelectorAll('img').length"), 0)
        self.assertNotIn('bad"', b.js("[...document.querySelectorAll('.run')].map(r => r.dataset.n).join(' ')"))


del Page, Http, Base

if __name__ == "__main__":
    unittest.main()
