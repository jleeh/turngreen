#!/usr/bin/env python3
"""Gatehouse watch page and HTTP API: a live view of the delegated jobs, plus the /v1 job routes.

    python3 -m gatehouse.watch [--port 8777] [--host 127.0.0.1]

It reads <home>/live/<job>.jsonl, the board from the config, and GPU and engine stats from the adapters named in the config
(gpu = ..., [engine] kind = ...; none by default). The server pushes updates to the page over Server-Sent Events (GET /api/stream).
Writes (hint, cancel, retry, delegate) need a loopback client, the same origin, JSON, and the token in <home>/api_token.
"""
import fcntl, stat
import argparse, hmac, ipaddress, json, math, os, pathlib, queue, re, secrets, subprocess, threading, time
import socketserver
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

import gatehouse.adapters as adapters
import gatehouse.config as config
import gatehouse.jobs as jobs
import gatehouse.health as health
from gatehouse.config import load

HERE = pathlib.Path(__file__).parent
CFG = load()
LIVE = pathlib.Path(CFG.home) / "live"
BOARD = pathlib.Path(CFG.board_file)
QUIET = pathlib.Path(CFG.quiet_file)
ENGINE = CFG.engine
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}
EXTRA_HOSTS = set()            # --host <name>: also answer to that name (opt-in network access)
WAITS = threading.BoundedSemaphore(8)   # /v1/wait holds a thread for up to 600 s
MAX_BODY = 1_000_000


def api_token():
    """Writes need this token (header X-Gatehouse-Token). It lives in <home>/api_token (mode 0600, in a 0700 home). The user's
    own tools can read it. Sandboxed model commands cannot. The page gets it only from the link that main() prints."""
    home = config.ensure_home(CFG.home)
    if home.stat().st_mode & 0o077:
        raise PermissionError("the Gatehouse home must be private")
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
    fd = os.open(home / "api_token", flags, 0o600)
    with os.fdopen(fd, "r+b") as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PermissionError("api_token must be a private regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.fchmod(fd, 0o600)
        token = f.read(1025).strip()
        if re.fullmatch(rb"[A-Za-z0-9_-]{32,1024}", token) and os.fstat(fd).st_size <= 1024:
            return token.decode("ascii")
        token = secrets.token_urlsafe(32)
        f.seek(0)
        f.write(token.encode("ascii"))
        f.truncate()
        return token


def alive(pid):
    try:
        if int(pid) <= 0:
            return False
        os.kill(int(pid), 0); return True
    except Exception:
        return False


_CACHE = {}
_CACHE_LOCK = threading.Lock()


def _health_event(t, e):
    """Small record for health.flags: only the fields it reads."""
    rec = {"type": t, "t": e["t"]}
    if t == "turn":
        rec["n"] = e["n"]
    elif t == "tool":
        rec["name"] = e["name"]
        if rec["name"] in ("run_check", "finish"):
            rec["result"] = str(e.get("result", ""))
        elif rec["name"] in ("replace_in_file", "write_file"):
            rec["result"] = "ok" if str(e.get("result", "")).startswith("ok") else ""
        # other tools: flags() needs only type, name and the result of checks. It also reads e.get("result") for edits, so store "" by default
        if rec["name"] not in ("run_check", "finish", "replace_in_file", "write_file"):
            rec["result"] = ""
    return rec


def _fold(entry, line_bytes):
    s = entry["summary"]
    health_events = entry["health"]
    try:
        e = json.loads(line_bytes)
    except Exception:
        return
    if not isinstance(e, dict):
        return
    try:
        t = e.get("type")
        if t == "start":
            s.update(start=e["t"], repo=e.get("repo"), owned=e.get("owned"), check=e.get("check"), pid=e.get("pid"),
                     max_turns=e.get("max_turns"), max_min=e.get("max_min"))
        elif t == "turn":
            s["turns"] = e["n"]
        elif t == "usage":
            s["tokens"] += (e.get("completion") or 0)
        elif t == "tool":
            if e["name"] in ("replace_in_file", "write_file") and str(e.get("result", "")).startswith("ok"):
                s["edits"] += 1
            if e["name"] in ("run_check", "finish"):
                s["checks"] += 1
                r = str(e.get("result", ""))
                s["last_check"] = "pass" if r.startswith(("PASS", "Verified")) else ("skip" if r.startswith("NOT RUN") else "fail")
        if t in ("delta", "turn", "usage", "tool_start", "tool", "status", "compact", "hint", "wait", "stall"):
            s["last_type"] = t; s["last_t"] = e["t"]
            if t in ("tool", "tool_start"):
                s["last_tool"] = e.get("name")
            if t == "delta" and e.get("kind") == "reasoning":
                s["last_think"] = (s.get("last_think", "") + e.get("text", ""))[-160:]
            if t == "turn":
                s["last_think"] = ""
        elif t == "end":
            s["status"] = e.get("status", "fail"); s["end"] = e["t"]; s["minutes"] = e.get("minutes")
            s["diffstat"] = e.get("diffstat"); s["branch"] = e.get("branch")
        if t in ("start", "turn", "tool"):
            health_events.append(_health_event(t, e))
    except (KeyError, TypeError, ValueError):
        pass


def summary(p):
    key = str(p)
    try:
        st = p.stat()
    except FileNotFoundError:
        with _CACHE_LOCK:
            _CACHE.pop(key, None)
        s = {"name": p.stem, "mtime": None, "turns": 0, "status": "running", "tokens": 0, "edits": 0, "checks": 0,
             "last_check": None}
        if s["status"] == "running" and not alive(s.get("pid", 0)):
            s["status"] = "stopped"
        s["flags"] = []
        return s
    try:
        with open(p, "rb") as f:
            head = f.read(256)          # a rerun with the same name truncates and rewrites the SAME inode, so compare the start
    except FileNotFoundError:
        head = b""
    with _CACHE_LOCK:
        ent = _CACHE.get(key)
        if (ent is None or ent["st_ino"] != st.st_ino or ent["st_dev"] != st.st_dev or st.st_size < ent["offset"]
                or head[:len(ent["head"])] != ent["head"]):
            ent = {"st_ino": st.st_ino, "st_dev": st.st_dev, "offset": 0, "head": head,
                   "summary": {"turns": 0, "status": "running", "tokens": 0, "edits": 0, "checks": 0,
                                "last_check": None},
                   "health": []}
            _CACHE[key] = ent
        if st.st_size > ent["offset"]:
            with open(p, "rb") as f:
                f.seek(ent["offset"])
                data = f.read()
            last_nl = data.rfind(b"\n")
            if last_nl != -1:
                chunk = data[:last_nl + 1]
                ent["offset"] += len(chunk)
                for line in chunk.splitlines():
                    if line.strip():
                        _fold(ent, line)
            # else: hold back the partial line and keep the offset
        summary_data = dict(ent["summary"])
        health_events = list(ent["health"])
    # build the returned dict (a copy, so callers cannot change the cache)
    full = {"name": p.stem, "mtime": st.st_mtime, **summary_data}
    if (pathlib.Path(CFG.home) / "cancelled" / p.stem).is_file():
        full["status"] = "cancelled"
    elif full.get("status") == "running" and not alive(full.get("pid", 0)):
        full["status"] = "stopped"
    try:
        full["flags"] = health.flags(health_events) if full["status"] == "running" else []
    except Exception:
        full["flags"] = []
    return full


GPU = {"t": 0, "data": {}}


def gpu():
    if time.time() - GPU["t"] < 1.5:
        return GPU["data"]
    d = adapters.gpu_stats(CFG.gpu)
    d.update(adapters.engine_stats(ENGINE))
    d["quiet"] = bool(CFG.quiet_file) and QUIET.exists()
    GPU.update(t=time.time(), data=d)
    return d


def live_files():
    """The 60 most recently active run logs with valid job names."""
    out = []
    for f in LIVE.glob("*.jsonl"):
        if jobs.NAME_RE.match(f.stem):
            try:
                out.append((f.stat().st_mtime, f))
            except FileNotFoundError:
                pass
    return [f for _, f in sorted(out, reverse=True)[:60]]


def tasks_payload():
    files = live_files()
    with _CACHE_LOCK:
        keep = {str(p) for p in files}
        for k in list(_CACHE):
            if k not in keep:
                del _CACHE[k]
    board = []
    try:
        board = json.loads(BOARD.read_text())
    except Exception:
        pass
    board = [item for item in board if isinstance(item, dict)] if isinstance(board, list) else []
    return {"tasks": [summary(p) for p in files], "board": board, "gpu": gpu(), "now": time.time(),
            "ui": (HERE / "index.html").stat().st_mtime, "model": CFG.model}


def queue_payload():
    return [{"name": j["name"], "state": j["state"]} for j in jobs.list_jobs() if j["state"] in ("waiting", "queued")]


class Hub:
    """Server-Sent Events: ONE watcher thread follows the live logs and the queue and pushes changes to every open page. The
    cost does not grow with the number of tabs. Messages (JSON, one per SSE event):
      {"type": "tasks", ...same as /api/tasks}       on any change, at least every 3 s (GPU stats, ages)
      {"type": "events", "name", "from", "next", "events": [...]}   complete new lines of a run log; from/next are byte offsets,
                                                     so a page applies a batch only where it continues its own position
      {"type": "reset", "name"}                      the log was rewritten (a rerun with the same name)
      {"type": "queue", "jobs": [{name, state}]}     waiting/queued jobs, on change"""
    MAX_CLIENTS = 16
    TICK = 0.25

    def __init__(self):
        self.clients = set(); self.lock = threading.Lock(); self.thread = None
        self.offsets = {}                    # name -> (inode, offset, prefix of first complete event)
        self.last_tasks = 0.0; self.queue_sig = None; self.queue_t = 0.0; self.last_queue = None

    def add(self):
        with self.lock:
            if len(self.clients) >= self.MAX_CLIENTS:
                return None
            q = queue.Queue(maxsize=4000); self.clients.add(q)
            if self.thread is None:
                self.thread = threading.Thread(target=self.run, daemon=True, name="sse-hub"); self.thread.start()
        q.put(json.dumps({"type": "tasks", **tasks_payload()}))
        q.put(json.dumps({"type": "queue", "jobs": self.last_queue if self.last_queue is not None else queue_payload()}))
        return q

    def remove(self, q):
        with self.lock:
            self.clients.discard(q)

    def broadcast(self, msg):
        data = json.dumps(msg)
        with self.lock:
            clients = list(self.clients)
        for q in clients:
            try:
                q.put_nowait(data)
            except queue.Full:           # a stalled page: drop it. EventSource reconnects and the page resyncs over HTTP
                with q.mutex:
                    q.queue.clear()
                q.put_nowait(None)
                self.remove(q)

    @staticmethod
    def _aligned_end(f, size):
        """Offset just after the last complete line (a writer can be mid-line)."""
        with open(f, "rb") as fh:
            fh.seek(max(0, size - 65536)); tail = fh.read(size - max(0, size - 65536))
        cut = tail.rfind(b"\n")
        return size - len(tail) + cut + 1 if cut >= 0 else max(0, size - len(tail))

    def scan_logs(self):
        changed = False; seen = set()
        for f in live_files():
            name = f.stem; seen.add(name)
            try:
                st = f.stat()
                with f.open("rb") as stream:
                    head = stream.read(256)
            except FileNotFoundError:
                continue
            prev = self.offsets.get(name)
            if prev is None:                 # first sight: pages load history over HTTP, so follow from here
                self.offsets[name] = (st.st_ino, self._aligned_end(f, st.st_size), head); changed = True; continue
            ino, off, previous_head = prev
            if st.st_ino != ino or st.st_size < off or not head.startswith(previous_head):
                self.offsets[name] = (st.st_ino, self._aligned_end(f, st.st_size), head)
                self.broadcast({"type": "reset", "name": name}); changed = True; continue
            if st.st_size > off:
                with open(f, "rb") as fh:
                    fh.seek(off); chunk = fh.read(2_000_000)
                cut = chunk.rfind(b"\n") + 1
                if cut:
                    evs = []
                    for line in chunk[:cut].splitlines():
                        try:
                            evs.append(json.loads(line)) if line.strip() else None
                        except ValueError:
                            pass
                    self.offsets[name] = (ino, off + cut, head)
                    self.broadcast({"type": "events", "name": name, "from": off, "next": off + cut, "events": evs}); changed = True
        for name in set(self.offsets) - seen:
            del self.offsets[name]
        return changed

    def scan_queue(self):
        qd = pathlib.Path(CFG.queue_dir); sig = []
        for d in (qd, qd / "launched", pathlib.Path(CFG.home) / "cancelled"):
            try:
                sig.append(d.stat().st_mtime_ns)
            except FileNotFoundError:
                sig.append(0)
        now = time.time()
        if sig != self.queue_sig or now - self.queue_t > 10:    # requires-paths can appear without a queue dir change
            self.queue_sig, self.queue_t = sig, now
            jobs_ = queue_payload()
            if jobs_ != self.last_queue:
                self.last_queue = jobs_
                self.broadcast({"type": "queue", "jobs": jobs_})

    def run(self):
        while True:
            try:
                with self.lock:
                    idle = not self.clients
                if idle:
                    self.offsets.clear(); time.sleep(0.5); continue
                changed = self.scan_logs()
                now = time.time()
                if (changed and now - self.last_tasks >= 1.0) or now - self.last_tasks >= 3.0:
                    self.last_tasks = now
                    self.broadcast({"type": "tasks", **tasks_payload()})
                self.scan_queue()
            except Exception as e:           # the watcher must never die
                print(f"sse hub: {e!r}", flush=True)
            time.sleep(self.TICK)


HUB = Hub()


SECURITY_HEADERS = [("X-Frame-Options", "DENY"), ("Content-Security-Policy", "frame-ancestors 'none'"),
                    ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer")]


class H(BaseHTTPRequestHandler):
    timeout = 60   # a client that stops sending in the middle of a request is dropped, not kept on a thread forever

    def log_message(self, *a):
        pass

    def end_headers(self):
        for k, v in SECURITY_HEADERS:   # no framing (clickjacking), no type sniffing, no referrer to other sites
            self.send_header(k, v)
        super().end_headers()

    def send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def _cross_site(self):
        """A request that a page of another site made the browser send (an <img>, a form, a script tag). Browsers mark it in
        Sec-Fetch-Site. Such a request must not even start work here: a wait, an event stream or a git diff."""
        return self.headers.get("Sec-Fetch-Site", "").lower() == "cross-site"

    # -- /v1 writes --
    def _loopback(self):
        try:
            return ipaddress.ip_address(self.client_address[0]).is_loopback
        except Exception:
            return False

    def _single_header(self, name):
        values = self.headers.get_all(name, [])
        return values[0] if len(values) == 1 else ""

    def _origin_ok(self):
        # Extra proxy names are read-only, including for clients without Origin.
        authority = self._single_header("Host").lower()
        port = self.server.server_port
        host = authority.removesuffix(f":{port}")
        if host not in LOOPBACK_HOSTS or (host == authority and port != 80):
            return False
        if "Origin" not in self.headers:
            return True
        origin = self._single_header("Origin").lower()
        return origin == f"http://{host}:{port}" or (port == 80 and origin == f"http://{host}")

    def _host_ok(self):
        """Only accept a single allowed name with an optional numeric port."""
        h = self._single_header("Host").lower()
        match = re.fullmatch(r"(\[::1\]|[a-z0-9_.-]+)(?::([0-9]{1,5}))?", h)
        if not match or not 0 < int(match[2] or 80) <= 65535:
            return False
        return match[1] in LOOPBACK_HOSTS or match[1] in EXTRA_HOSTS

    def _write_ok(self):
        if not self._loopback():
            self.send(403, json.dumps({"error": "loopback only"})); return False
        if not self._origin_ok():
            self.send(403, json.dumps({"error": "cross-origin write refused"})); return False
        ct = self._single_header("Content-Type").split(";")[0].strip().lower()
        if ct != "application/json":
            self.send(415, json.dumps({"error": "content-type must be application/json"})); return False
        if not hmac.compare_digest(self._single_header("X-Gatehouse-Token").encode(), self.server.token.encode()):
            self.send(403, json.dumps({"error": "missing or wrong key: open the link that `gatehouse watch` printed "
                                                    "(it ends in #key=...), or send X-Gatehouse-Token from <home>/api_token"})); return False
        length = self._single_header("Content-Length")
        if "Transfer-Encoding" in self.headers or not re.fullmatch(r"[0-9]{1,18}", length):
            self.send(400, json.dumps({"error": "bad Content-Length"})); return False
        if int(length) > MAX_BODY:
            self.send(413, json.dumps({"error": "body too large"})); return False
        return True

    def _body_json(self):
        n = int(self.headers["Content-Length"])
        raw = self.rfile.read(n)
        if len(raw) != n:
            return None
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None

    def _job_name(self, path):
        m = re.fullmatch(r"/v1/jobs/([^/]+)", path)
        return m.group(1) if m else None

    def _known(self, name):
        try:
            jobs.status(name); return True
        except jobs.JobError:
            return False

    def stream(self):
        q = HUB.add()
        if q is None:
            return self.send(503, json.dumps({"error": "too many open pages"}))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream"); self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no"); self.end_headers()
        try:
            self.wfile.write(b"retry: 2000\n\n")
            while True:
                try:
                    msg = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b"event: ping\ndata: {}\n\n"); continue
                if msg is None:
                    break
                self.wfile.write(b"data: " + msg.encode() + b"\n\n")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            HUB.remove(q)

    def do_POST(self):
        if not self._host_ok():
            return self.send(421, json.dumps({"error": "unexpected Host header"}))
        if self._cross_site():
            return self.send(403, json.dumps({"error": "cross-site request refused"}))
        if not self._write_ok():
            return
        u = urlparse(self.path)
        if u.path == "/v1/jobs":
            body = self._body_json()
            if body is None:
                return self.send(400, json.dumps({"error": "bad JSON"}))
            try:
                out = jobs.delegate(name=body.get("name"), repo=body.get("repo"), owned=body.get("owned"),
                                    check=body.get("check"), brief=body.get("brief"),
                                    guards=body.get("guards", ()), requires=body.get("requires", ()),
                                    env=body.get("env"), extra_args=body.get("extra_args", ()))
            except jobs.JobError as e:
                return self.send(400, json.dumps({"error": str(e)}))
            except Exception as e:
                return self.send(400, json.dumps({"error": str(e)}))
            return self.send(201, json.dumps(out))
        m2 = re.fullmatch(r"/v1/jobs/([^/]+)/(hint|cancel|retry)", u.path)
        if m2:
            name, action = m2.group(1), m2.group(2)
            if not self._known(name):
                return self.send(404, json.dumps({"error": f"unknown job: {name}"}))
            body = self._body_json()
            if body is None:
                return self.send(400, json.dumps({"error": "expected a JSON object"}))
            try:
                if action == "hint":
                    out = jobs.hint(name, body.get("text", "")); code = 200
                elif action == "cancel":
                    out = jobs.cancel(name); code = 200
                else:
                    out = jobs.retry(name, body.get("feedback")); code = 201
            except jobs.JobError as e:
                msg = str(e)
                # unknown jobs are handled above. Other job errors give 400
                return self.send(400, json.dumps({"error": msg}))
            except Exception as e:
                return self.send(400, json.dumps({"error": str(e)}))
            return self.send(code, json.dumps(out))
        self.send(404, "{}")

    def do_GET(self):
        if not self._host_ok():
            return self.send(421, json.dumps({"error": "unexpected Host header"}))
        if self._cross_site():
            return self.send(403, json.dumps({"error": "cross-site request refused"}))
        u = urlparse(self.path); q = parse_qs(u.query)
        if u.path == "/v1/jobs":
            try:
                return self.send(200, json.dumps({"jobs": jobs.list_jobs()}))
            except Exception as e:
                return self.send(400, json.dumps({"error": str(e)}))
        m = re.fullmatch(r"/v1/jobs/([^/]+)", u.path)
        if m:
            name = m.group(1)
            try:
                return self.send(200, json.dumps(jobs.status(name)))
            except jobs.JobError:
                return self.send(404, json.dumps({"error": f"unknown job: {name}"}))
            except Exception as e:
                return self.send(500, json.dumps({"error": str(e)}))
        m = re.fullmatch(r"/v1/jobs/([^/]+)/diff", u.path)
        if m:
            name = m.group(1)
            try:
                return self.send(200, json.dumps(jobs.diff(name)))
            except jobs.JobError:
                return self.send(404, json.dumps({"error": f"unknown job: {name}"}))
            except Exception as e:
                return self.send(400, json.dumps({"error": str(e)}))
        if u.path == "/v1/wait":
            names = [x for x in q.get("names", [""])[0].split(",") if x]
            if not names:
                return self.send(400, json.dumps({"error": "names is required"}))
            for n in names:
                try:
                    jobs.status(n)
                except jobs.JobError:
                    return self.send(404, json.dumps({"error": f"unknown job: {n}"}))
            try:
                timeout = float(q.get("timeout", ["600"])[0])
            except ValueError:
                timeout = float("nan")
            if not math.isfinite(timeout) or timeout < 0:
                return self.send(400, json.dumps({"error": "timeout must be a finite number of seconds, 0 or more"}))
            timeout = min(timeout, 600)
            if not WAITS.acquire(blocking=False):
                return self.send(503, json.dumps({"error": "too many waits in progress"}))
            try:
                out = jobs.wait(names, timeout=timeout)
            except jobs.JobError:
                return self.send(404, json.dumps({"error": "unknown job"}))
            finally:
                WAITS.release()
            if out is None:
                return self.send(408, json.dumps({"timeout": True}))
            return self.send(200, json.dumps(out))
        if u.path in ("/", "/index.html"):
            # the page holds no key. The user opens the link that `gatehouse watch` prints once: its #key=... fragment never
            # reaches a server, and the page keeps the key in its own (per-origin) storage. A program that loads this page,
            # for example a sandboxed command with network access, gets no key.
            return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if u.path == "/api/tasks":
            return self.send(200, json.dumps(tasks_payload()))
        if u.path == "/api/stream":
            return self.stream()
        if u.path == "/api/events":
            name = q.get("name", [""])[0]
            try:
                off = int(q.get("from", ["0"])[0])
            except ValueError:
                return self.send(400, json.dumps({"error": "from must be an integer"}))
            if not jobs.NAME_RE.match(name):
                return self.send(404, "{}")
            p = LIVE / f"{name}.jsonl"
            if not p.exists():
                return self.send(404, "{}")
            with open(p, "rb") as f:
                if off < 0:   # from=-N: only the last N bytes, starting at the next line boundary (the wall opens 12 panes at once)
                    start = max(0, p.stat().st_size + off)
                    if start > 0:
                        f.seek(start - 1); f.readline(); start = f.tell()
                    off = start
                f.seek(off); chunk = f.read(2_000_000)
            more = len(chunk) >= 2_000_000                  # the page asks again for the rest (no polling loop does this any more)
            cut = chunk.rfind(b"\n") + 1; chunk = chunk[:cut]
            evs = []
            for l in chunk.splitlines():
                try:
                    evs.append(json.loads(l)) if l.strip() else None
                except ValueError:
                    pass
            return self.send(200, json.dumps({"events": evs, "next": off + cut, "from": off, "more": more}))
        self.send(404, "{}")


class Server(ThreadingHTTPServer):
    daemon_threads = True          # open event streams must not block a restart

    def server_bind(self):
        # HTTPServer.server_bind calls socket.getfqdn(), a reverse DNS lookup that can stall for many seconds, for example on macOS.
        # The name is not used, so skip the lookup.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), self.server_address[1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8777)
    ap.add_argument("--host", default="127.0.0.1",
                    help="address to listen on (default loopback only). Anything else exposes the read-only views to the network.")
    ap.add_argument("--allow-host", action="append", default=[],
                    help="a host name or address browsers use for this server, directly (with --host) or through a local proxy (repeatable)")
    a = ap.parse_args()
    # --allow-host also works on a loopback bind: a local reverse proxy forwards with the public
    # name in Host. Writes still need a loopback Origin plus the key, so proxied viewers can only read.
    EXTRA_HOSTS.update(h.lower() for h in a.allow_host)
    if a.host not in ("127.0.0.1", "localhost", "::1"):
        EXTRA_HOSTS.update(h.lower() for h in [a.host, *a.allow_host] if h not in ("0.0.0.0", "::"))
        print(f"WARNING: listening on {a.host}: runs, briefs, logs and diffs are readable from the network (writes stay local). "
              f"Browsers must use one of: {sorted(EXTRA_HOSTS) or 'nothing yet: add --allow-host <name or address>'}", flush=True)
    with Server((a.host, a.port), H, bind_and_activate=False) as server:
        server.server_bind()
        server.token = api_token()
        LIVE.mkdir(exist_ok=True)
        server.server_activate()
        print(f"Gatehouse watch listening on {a.host}:{server.server_port}", flush=True)
        if a.host in LOOPBACK_HOSTS or a.host == "0.0.0.0":
            print(f"To use the hint, cancel and retry buttons, open this link once: "
                  f"http://localhost:{server.server_port}/#key={server.token}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
