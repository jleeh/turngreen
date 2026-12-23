"""The watch page gets pushed data. It does not poll.

GET /api/stream (Server-Sent Events). One watcher thread on the server follows the run logs and the queue. It pushes to every
open page: {"type": "tasks"}, {"type": "events", name, from, next, events}, {"type": "reset", name}, {"type": "queue", jobs}.
A pane loads its history once over HTTP. It applies a pushed batch only if the batch continues its own byte offset. Otherwise it catches up
over HTTP. So a reconnect or a race cannot duplicate or drop lines.
"""
import json, socket, time, unittest
from tests.test_ui import Page


class SSE:
    def __init__(self, port, host=None):
        self.s = socket.create_connection(("127.0.0.1", port), 5); self.s.settimeout(0.3); self.buf = b""
        self.s.sendall(f"GET /api/stream HTTP/1.1\r\nHost: {host or f'127.0.0.1:{port}'}\r\nAccept: text/event-stream\r\n\r\n".encode())
        self.status = None

    def _fill(self):
        try:
            chunk = self.s.recv(65536)
        except socket.timeout:
            return
        if not chunk:
            raise ConnectionError("closed")
        self.buf += chunk
        if self.status is None and b"\r\n" in self.buf:
            self.status = int(self.buf.split(b" ", 2)[1])

    def messages(self, until, timeout=8):
        """Read SSE data messages until until(msg) is true. Return all the messages seen."""
        seen, end = [], time.time() + timeout
        while time.time() < end:
            self._fill()
            while b"\n\n" in self.buf:
                block, self.buf = self.buf.split(b"\n\n", 1)
                for line in block.split(b"\n"):
                    if line.startswith(b"data: "):
                        m = json.loads(line[6:]); seen.append(m)
                        if until(m):
                            return seen
        raise AssertionError(f"no matching message in {timeout}s; got types {[m.get('type') for m in seen]}")

    def status_of(self):
        """Status line of a refused stream. The server closes the connection after it."""
        for _ in range(30):
            try:
                self._fill()
            except ConnectionError:
                break
            if self.status:
                break
        return self.status

    def close(self):
        self.s.close()


class Stream(Page):
    def sse(self, **kw):
        c = SSE(self.port, **kw); self.addCleanup(c.close); return c

    def append(self, name, evs):
        p = self.live / f"{name}.jsonl"
        before = p.stat().st_size
        with open(p, "a") as f:
            f.write("".join(json.dumps(e) + "\n" for e in evs))
        return before, p.stat().st_size

    def test_snapshot_then_events_with_offsets(self):
        c = self.sse()
        seen = c.messages(lambda m: m["type"] == "queue")
        tasks = next(m for m in seen if m["type"] == "tasks")
        self.assertIn("run1", [t["name"] for t in tasks["tasks"]]); self.assertEqual(c.status, 200)
        time.sleep(0.6)                                     # the watcher has seen the files
        a, b = self.append("run1", [{"t": time.time(), "type": "status", "text": "pushed-1"},
                                     {"t": time.time(), "type": "status", "text": "pushed-2"}])
        t0 = time.time()
        m = c.messages(lambda m: m["type"] == "events" and m["name"] == "run1")[-1]
        self.assertLess(time.time() - t0, 1.5, "pushed within the watcher tick, not on a poll")
        self.assertEqual((m["from"], m["next"]), (a, b))
        self.assertEqual([e["text"] for e in m["events"]], ["pushed-1", "pushed-2"])

    def test_partial_line_waits_for_its_newline(self):
        c = self.sse(); c.messages(lambda m: m["type"] == "queue"); time.sleep(0.6)
        p = self.live / "run1.jsonl"; line = json.dumps({"t": time.time(), "type": "status", "text": "half"}) + "\n"
        with open(p, "a") as f:
            f.write(line[:10])
        time.sleep(0.8)
        with open(p, "a") as f:
            f.write(line[10:])
        m = c.messages(lambda m: m["type"] == "events" and m["name"] == "run1")[-1]
        self.assertEqual([e["text"] for e in m["events"]], ["half"])

    def test_rewrite_sends_reset(self):
        c = self.sse(); c.messages(lambda m: m["type"] == "queue"); time.sleep(0.6)
        (self.live / "fail1.jsonl").write_text(json.dumps({"t": time.time(), "type": "start", "pid": 1}) + "\n")
        c.messages(lambda m: m["type"] == "reset" and m["name"] == "fail1")

    def test_same_inode_rewrite_with_longer_log_sends_reset(self):
        c = self.sse(); c.messages(lambda m: m["type"] == "queue"); time.sleep(0.6)
        self.write_live("fail1", [{"t": time.time(), "type": "start", "name": "fail1", "brief": "new" * 1000}])
        c.messages(lambda m: m["type"] == "reset" and m["name"] == "fail1", timeout=3)

    def test_queue_changes_are_pushed(self):
        c = self.sse(); c.messages(lambda m: m["type"] == "queue"); time.sleep(0.6)
        spec = {"name": "q-new", "repo": str(self.env.repo), "args": ["--owned", "calc.py", "--check", "true", "--brief", "x"],
                "env": {}, "requires": []}
        (self.q / "q-new.json").write_text(json.dumps(spec))
        m = c.messages(lambda m: m["type"] == "queue" and any(j["name"] == "q-new" for j in m["jobs"]))[-1]
        self.assertEqual([j["state"] for j in m["jobs"] if j["name"] == "q-new"], ["queued"])

    def test_host_checked_and_clients_capped(self):
        self.assertEqual(self.sse(host="attacker.example").status_of(), 421)
        cs = [self.sse() for _ in range(16)]
        for c in cs:
            c.messages(lambda m: m["type"] == "tasks")
        self.assertEqual(self.sse().status_of(), 503)

    def test_page_uses_the_stream_not_polling(self):
        b = self.page(); self.view(b, 1600, 900) if hasattr(self, "view") else None
        b.wait("document.querySelector('.pane[data-n=\"run1\"]')")
        time.sleep(1.5)                                       # the initial history loads are done
        b.js("window.__fetches = 0; const f = window.fetch; window.fetch = (...a) => { window.__fetches++; return f(...a); }")
        time.sleep(0.5)
        self.append("run1", [{"t": time.time(), "type": "status", "text": "streamed-to-the-page"}])
        b.wait("document.querySelector('.pane[data-n=\"run1\"]').textContent.includes('streamed-to-the-page')", timeout=4)
        time.sleep(4)
        self.assertLessEqual(b.js("window.__fetches"), 2, "no polling loops: updates arrive over the event stream")
        self.assertEqual(b.js("document.querySelector('.pane[data-n=\"run1\"]').textContent.split('streamed-to-the-page').length - 1"), 1)
        self.assertTrue(b.js("!!window.__es && window.__es.readyState === 1"), "EventSource open")

    def test_load_all_fetches_beyond_one_chunk(self):
        t0 = time.time() - 600
        evs = [{"t": t0, "type": "start", "name": "big2", "repo": str(self.env.repo), "owned": "calc.py", "check": "c",
                "pid": self.sleeper.pid, "max_turns": 9, "max_min": 9, "brief": "b"}]
        evs += [{"t": t0 + 1 + i, "type": "status", "text": f"line {i} " + "y" * 400} for i in range(7000)]   # about 3 MB, which is more than one 2 MB chunk
        self.spec("big2"); self.write_live("big2", evs)
        b = self.page(); p = self.pin(b, "big2")
        b.wait(f"document.querySelector('{p} .earlier button')")
        b.js(f"document.querySelector('{p} .earlier button').click()")
        b.wait(f"document.querySelector('{p} .pb').textContent.includes('line 6999 ')", timeout=60)
        self.assertTrue(b.js(f"!!document.querySelector('{p} .head')"))
        self.assertEqual(b.js(f"document.querySelector('{p} .pb').textContent.split('line 3500 ').length - 1"), 1)


del Page

if __name__ == "__main__":
    unittest.main()
