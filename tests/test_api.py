"""Surfaces over gatehouse.jobs: HTTP routes on the watch server (`python -m gatehouse.watch --port N`) and an MCP server on stdio
(`python -m gatehouse.mcp`, newline-delimited JSON-RPC 2.0). Both are thin: all behavior comes from gatehouse.jobs.

A job's check is a shell command, so a write route can run remote code. Write routes must refuse browser cross-origin requests
(an Origin header that is not the server's own gets 403, and a body that is not application/json gets 415). They must also refuse clients that are not on loopback (403).
"""
import json, os, pathlib, select, signal, socket, subprocess, time, unittest, urllib.error, urllib.request
from tests.harness.fixture import Env, ROOT, PY
from tests.harness.mockllm import MockLLM

FIX = {"name": "replace_in_file", "args": {"path": "calc.py", "old": "return a - b", "new": "return a + b"}}
FINISH = {"name": "finish", "args": {}}
TOOLS = {"delegate", "status", "list", "wait", "diff", "hint", "cancel", "retry"}


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class Base(unittest.TestCase):
    def setUp(self):
        self.env = Env(); self.q = self.env.tmp / "queue"; self.llm = None; self.url = "http://127.0.0.1:9"; self.procs = []

    def tearDown(self):
        for p in self.procs:
            p.kill(); p.wait()
            for s in (p.stdin, p.stdout, p.stderr):
                if s:
                    s.close()
        live = self.env.gh / "live"
        for f in live.glob("*.jsonl") if live.exists() else []:
            try:
                os.killpg(json.loads(f.read_text().splitlines()[0])["pid"], signal.SIGKILL)
            except Exception:
                pass
        if self.llm:
            self.llm.close()
        self.env.cleanup()

    def e(self):
        return self.env.env(self.url, GATEHOUSE_QUEUE=self.q, GATEHOUSE_MAX_RUNS_FILE=self.env.tmp / "no-such-file",
                            GATEHOUSE_STAGGER_S=0, GATEHOUSE_MIN_FREE_GB=0, GATEHOUSE_MAX_RUNS=4,
                            GATEHOUSE_BOARD=self.env.tmp / "board.json")

    def job(self, name, **kw):
        return {"name": name, "repo": str(self.env.repo), "owned": "calc.py", "check": f"{PY} check_add.py",
                "brief": "Fix add() in calc.py.", **kw}


class Http(Base):
    def __init_subclass__(cls, **kw):
        # subclasses reuse this fixture, not its tests: an inherited test would run again for every subclass
        super().__init_subclass__(**kw)
        for n in [n for n in vars(Http) if n.startswith("test_") and n not in vars(cls)]:
            setattr(cls, n, None)

    def setUp(self):
        super().setUp()
        self.mock = None

    def start(self):
        self.port = free_port()
        p = subprocess.Popen([PY, "-m", "gatehouse.watch", "--port", str(self.port)], cwd=str(ROOT), env=self.e(),
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.procs.append(p)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close(); return
            except OSError:
                time.sleep(0.1)
        self.fail("watch server did not start: " + p.stderr.read().decode()[-1000:] if p.poll() is not None else "timeout")

    def req(self, method, path, body=None, headers=None, raw=None, timeout=150):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        h = {"Content-Type": "application/json"} if data is not None and raw is None else {}
        tok = self.env.gh / "api_token"
        if method == "POST" and tok.exists():
            h["X-Gatehouse-Token"] = tok.read_text().strip()
        h.update(headers or {})
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=timeout) as f:
                return f.status, json.loads(f.read() or b"{}")
        except urllib.error.HTTPError as err:
            txt = err.read()
            try:
                return err.code, json.loads(txt or b"{}")
            except json.JSONDecodeError:
                return err.code, {"_raw": txt.decode(errors="replace")}

    def test_delegate_list_status_hint_cancel(self):
        self.start()
        code, out = self.req("POST", "/v1/jobs", self.job("h1", guards=[f"{PY} guard_mul.py"], extra_args=["--max-turns", "5"]))
        self.assertEqual(code, 201, out)
        self.assertEqual((out["name"], out["state"]), ("h1", "queued"))
        spec = json.loads((self.q / "h1.json").read_text())
        self.assertIn(f"{PY} guard_mul.py", spec["args"]); self.assertEqual(spec["args"][-2:], ["--max-turns", "5"])
        code, out = self.req("GET", "/v1/jobs")
        self.assertEqual((code, [j["name"] for j in out["jobs"]]), (200, ["h1"]))
        self.assertEqual(self.req("GET", "/v1/jobs/h1")[1]["state"], "queued")
        self.assertEqual(self.req("GET", "/v1/jobs/nope")[0], 404)
        self.assertEqual(self.req("POST", "/v1/jobs/h1/hint", {"text": "Use +."})[0], 200)
        self.assertIn("Use +.", (self.env.gh / "hints" / "h1.md").read_text())
        code, out = self.req("POST", "/v1/jobs/h1/cancel", {})
        self.assertEqual((code, out["state"]), (200, "cancelled"))
        code, out = self.req("GET", "/v1/wait?names=h1&timeout=5")
        self.assertEqual((code, out["state"]), (200, "cancelled"))

    def test_errors(self):
        self.start()
        code, out = self.req("POST", "/v1/jobs", self.job("../x"))
        self.assertEqual(code, 400); self.assertIn("error", out)
        self.req("POST", "/v1/jobs", self.job("q1"))
        self.assertEqual(self.req("POST", "/v1/jobs", self.job("q1"))[0], 400, "duplicate name")
        self.assertEqual(self.req("POST", "/v1/jobs/q1/retry", {"feedback": "x"})[0], 400, "queued job cannot be retried")
        self.assertEqual(self.req("POST", "/v1/jobs/nope/hint", {"text": "x"})[0], 404)
        code, out = self.req("GET", "/v1/wait?names=q1&timeout=1")
        self.assertEqual(code, 408); self.assertTrue(out.get("timeout"))
        self.assertEqual(self.req("POST", "/v1/jobs", raw=b"{not json", headers={"Content-Type": "application/json"})[0], 400)

    def test_cross_origin_writes_refused(self):
        self.start()
        code, _ = self.req("POST", "/v1/jobs", self.job("x1"), headers={"Origin": "http://evil.example"})
        self.assertEqual(code, 403)
        code, _ = self.req("POST", "/v1/jobs", self.job("x1"), headers={"Origin": f"http://127.0.0.1:{self.port + 1}"})
        self.assertEqual(code, 403, "another local web app (other port) is another origin")
        code, _ = self.req("POST", "/v1/jobs", raw=json.dumps(self.job("x2")).encode(), headers={"Content-Type": "text/plain"})
        self.assertEqual(code, 415)
        self.assertEqual(list(self.q.glob("*.json")) if self.q.exists() else [], [], "no job may be created")
        code, _ = self.req("POST", "/v1/jobs", self.job("x3"), headers={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(code, 201, "the server's own page may write")

    def test_invalid_bodies_do_not_change_job_state(self):
        self.start()
        self.assertEqual(self.req("POST", "/v1/jobs", self.job("pending"))[0], 201)
        for raw in (b"{", b"null", b"[]", b""):
            code, _ = self.req("POST", "/v1/jobs/pending/cancel", raw=raw, headers={"Content-Type": "application/json"})
            self.assertEqual(code, 400)
        self.assertEqual(self.req("GET", "/v1/jobs/pending")[1]["state"], "queued")
        for kw in ({"brief": " "}, {"owned": " , "}, {"guards": {}}, {"extra_args": ["--unknown"]}):
            self.assertEqual(self.req("POST", "/v1/jobs", self.job("invalid", **kw))[0], 400)
            self.assertFalse((self.env.gh / "briefs/invalid.md").exists())

    def test_end_to_end_over_http(self):
        self.llm = MockLLM([{"calls": [FIX]}, {"calls": [FINISH]}]); self.url = self.llm.url
        self.start()
        self.assertEqual(self.req("POST", "/v1/jobs", self.job("e1"))[0], 201)
        r = subprocess.run([PY, "-m", "gatehouse.dispatch", "--once"], cwd=str(ROOT), env=self.e(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        code, out = self.req("GET", "/v1/wait?names=e1&timeout=120")
        self.assertEqual((code, out["state"]), (200, "pass"))
        code, out = self.req("GET", "/v1/jobs/e1/diff")
        self.assertEqual(code, 200); self.assertIn("+    return a + b", out["diff"])
        code, out = self.req("POST", "/v1/jobs/e1/retry", {"feedback": "Also add a docstring."})
        self.assertEqual((code, out["name"]), (201, "e1-r2"))

    def test_page_and_old_api_still_served(self):
        self.start()
        self.assertEqual(self.req("GET", "/api/tasks")[0], 200)
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=10) as f:
            self.assertIn(b"<title>Gatehouse", f.read())


class Mcp(Base):
    def start(self):
        self.p = subprocess.Popen([PY, "-m", "gatehouse.mcp"], cwd=str(ROOT), env=self.e(), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.procs.append(self.p); self.n = 0

    def send(self, method, params=None, notify=False, timeout=30):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self.n += 1; msg["id"] = self.n
        self.p.stdin.write((json.dumps(msg) + "\n").encode()); self.p.stdin.flush()
        if notify:
            return None
        end = time.time() + timeout
        while time.time() < end:
            r, _, _ = select.select([self.p.stdout], [], [], max(0.0, end - time.time()))
            if not r:
                break
            line = self.p.stdout.readline()
            if not line:
                self.fail("mcp server exited: " + self.p.stderr.read().decode()[-1500:])
            resp = json.loads(line)
            if resp.get("id") == self.n:
                return resp
        self.fail(f"no response to {method}")

    def call(self, tool, args, timeout=30):
        resp = self.send("tools/call", {"name": tool, "arguments": args}, timeout=timeout)
        res = resp["result"]
        return res.get("isError", False), json.loads(res["content"][0]["text"])

    def handshake(self):
        self.start()
        r = self.send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
        self.send("notifications/initialized", notify=True)
        return r

    def test_initialize_and_tools(self):
        r = self.handshake()["result"]
        self.assertEqual(r["serverInfo"]["name"], "gatehouse")
        self.assertIn("tools", r["capabilities"])
        self.assertTrue(r["protocolVersion"])
        tools = self.send("tools/list")["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, TOOLS)
        for t in tools:
            self.assertEqual(t["inputSchema"]["type"], "object", t["name"]); self.assertTrue(t["description"], t["name"])
        d = next(t for t in tools if t["name"] == "delegate")["inputSchema"]
        self.assertTrue({"name", "repo", "owned", "check", "brief"} <= set(d["required"]))
        self.assertEqual(self.send("ping")["result"], {})
        self.assertEqual(self.send("no/such/method")["error"]["code"], -32601)
        self.p.stdin.write(b"{not json\n"); self.p.stdin.flush()
        self.assertEqual(json.loads(self.p.stdout.readline())["error"]["code"], -32700)
        err, out = self.call("delegate", {"name": "z1", "repo": "/nonexistent", "owned": "a", "check": "true", "brief": "x"})
        self.assertTrue(err); self.assertIn("git", out["error"])

    def test_tool_calls(self):
        self.handshake()
        err, out = self.call("delegate", self.job("m1"))
        self.assertFalse(err, out); self.assertEqual((out["name"], out["state"]), ("m1", "queued"))
        self.assertTrue((self.q / "m1.json").exists())
        err, out = self.call("list", {})
        self.assertEqual([j["name"] for j in out["jobs"]], ["m1"])
        err, out = self.call("status", {"name": "nope"})
        self.assertTrue(err); self.assertIn("error", out)
        t = time.time()
        err, out = self.call("wait", {"names": ["m1"], "timeout": 1})
        self.assertFalse(err); self.assertTrue(out.get("timeout")); self.assertLess(time.time() - t, 10)
        self.assertFalse(self.call("hint", {"name": "m1", "text": "Line 2."})[0])
        self.assertIn("Line 2.", (self.env.gh / "hints" / "m1.md").read_text())
        err, out = self.call("cancel", {"name": "m1"})
        self.assertEqual(out["state"], "cancelled")
        err, out = self.call("retry", {"name": "m1", "feedback": "Try again."})
        self.assertFalse(err, out); self.assertEqual(out["name"], "m1-r2")
        err, out = self.call("diff", {"name": "m1"})
        self.assertFalse(err, out); self.assertEqual(out["diff"], "")

    def test_invalid_mcp_wait_and_retry_arguments_are_rejected(self):
        self.handshake()
        self.assertFalse(self.call("delegate", self.job("m"))[0])
        self.assertFalse(self.call("cancel", {"name": "m"})[0])
        for args in ({"names": "m"}, {"names": ["m"], "timeout": "oops"}, {"names": ["m"], "timeout": True}):
            self.assertTrue(self.call("wait", args)[0], args)
        self.assertTrue(self.call("retry", {"name": "m"})[0])
        self.assertFalse((self.q / "m-r2.json").exists())
        self.assertEqual(self.send("tools/call", ["bad"])["error"]["code"], -32602)


if __name__ == "__main__":
    unittest.main()
