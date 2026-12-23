"""A scripted chat server with an OpenAI-compatible API, for end-to-end worker tests (standard library only).

Each streamed /v1/chat/completions request takes the next scripted turn and answers with SSE chunks:
    {"calls": [{"name": "replace_in_file", "args": {...}}, ...], "content": "optional text", "before": optional callable}
When the script is empty, the server answers with plain text and no tool calls. The worker treats that as idle and stops after 3.
Requests that are not streamed (history compaction) get a fixed summary. The server keeps every request body in `requests` for assertions.
"""
import json, threading
import socketserver
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler


class _Server(ThreadingHTTPServer):
    def server_bind(self):   # no getfqdn(): its reverse DNS lookup can stall for many seconds on macOS
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), self.server_address[1]


class MockLLM:
    def __init__(self, script=None):
        self.script = list(script or [])
        self.requests = []
        self.meta = []          # per request: path and Authorization header
        self.lock = threading.Lock()
        mock = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def do_GET(self):
                body = json.dumps({"object": "list", "data": [{"id": "mock", "object": "model"}]}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n) or b"{}")
                with mock.lock:
                    mock.requests.append(req)
                    mock.meta.append({"path": self.path, "auth": self.headers.get("Authorization")})
                    turn = mock.script.pop(0) if (req.get("stream") and mock.script) else None
                if not req.get("stream"):
                    body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "summary of the work so far"}}],
                                       "usage": {"prompt_tokens": 10, "completion_tokens": 5}}).encode()
                    self.send_response(200); self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body); return
                turn = turn or {"content": "I have nothing more to do."}
                if callable(turn.get("before")):   # a test action at this point of the run, for example writing a lead hint
                    turn["before"]()
                self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()

                def chunk(d):
                    self.wfile.write(b"data: " + json.dumps(d).encode() + b"\n\n"); self.wfile.flush()
                if turn.get("content"):
                    chunk({"choices": [{"index": 0, "delta": {"content": turn["content"]}}]})
                for i, c in enumerate(turn.get("calls", [])):
                    chunk({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": i, "id": f"call_{len(mock.requests)}_{i}",
                           "type": "function", "function": {"name": c["name"], "arguments": json.dumps(c.get("args", {}))}}]}}]})
                chunk({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if turn.get("calls") else "stop"}]})
                chunk({"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 20}})
                self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()

        self.server = _Server(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown(); self.server.server_close()

    # helpers for assertions
    def tool_names(self, i):
        return [t["function"]["name"] for t in self.requests[i].get("tools", [])]

    def last_user_text(self, i):
        us = [m for m in self.requests[i]["messages"] if m["role"] == "user"]
        return str(us[-1]["content"]) if us else ""

    def streamed(self):
        return [r for r in self.requests if r.get("stream")]
