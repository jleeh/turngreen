#!/usr/bin/env python3
"""Show the watch page with made-up demo jobs. No model and no repository are needed.

    python3 scripts/demo.py                      # open the printed URL, press Ctrl+C to stop
    python3 scripts/demo.py --screenshots DIR    # write watch-dark.png and watch-light.png to DIR, then exit

The demo writes event logs into a temporary home folder and starts the watch server on it. Four jobs look like they
run (each has a sleeping process with the job name), one passed, one failed, and two wait in the queue.
"""
import argparse, json, os, pathlib, shutil, signal, socket, subprocess, sys, tempfile, time

ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/srv/demo/shop-api"

JOBS = {
    "rate-limit-login": dict(owned="api/auth.py", check="pytest -q tests/test_rate_limit.py", minutes=11, state="running", steps=[
        ("think", "The check wants a 429 after five failed logins from one IP within a minute. I will read auth.py first."),
        ("tool", "read_file", {"path": "api/auth.py", "start_line": 1, "end_line": 80}, "def login(request):\n    user = find_user(request.json['email'])\n    ..."),
        ("tool", "search", {"pattern": "RateLimiter", "path": "api"}, "api/limits.py:12: class RateLimiter:"),
        ("turn",),
        ("think", "There is a RateLimiter in limits.py. I can use it with a key per client IP and a window of 60 seconds."),
        ("tool", "replace_in_file", {"path": "api/auth.py", "old": "def login(request):\n    user = find_user(request.json['email'])",
                                     "new": "LOGIN_LIMIT = RateLimiter(max_calls=5, window_s=60)\n\ndef login(request):\n    if not LOGIN_LIMIT.allow(request.remote_addr):\n        return error(429, 'too many attempts')\n    user = find_user(request.json['email'])"},
         "ok: replaced 2 lines with 6"),
        ("tool", "run_check", {}, "FAIL 1 of 4: test_limit_resets_after_window\n  expected 200, got 429"),
        ("turn",),
        ("think", "The limit does not reset. The test uses a fake clock, so the limiter must take the clock from the request context"),
    ]),
    "csv-export-orders": dict(owned="api/export.py,api/formats.py", check="pytest -q tests/test_export.py", minutes=7, state="running", steps=[
        ("think", "The export must quote fields that contain commas and write dates as ISO 8601."),
        ("tool", "read_file", {"path": "api/export.py"}, "def export_orders(rows):\n    return '\\n'.join(','.join(map(str, r)) for r in rows)"),
        ("tool", "replace_in_file", {"path": "api/export.py", "old": "    return '\\n'.join(','.join(map(str, r)) for r in rows)",
                                     "new": "    out = io.StringIO()\n    w = csv.writer(out)\n    for r in rows:\n        w.writerow([iso(v) for v in r])\n    return out.getvalue()"},
         "ok: replaced 1 line with 5"),
        ("tool", "run_check", {}, "FAIL 2 of 9: test_header_row, test_empty_export"),
        ("turn",),
        ("think", "Two left: the header row and the empty case. The header names come from formats.ORDER_COLUMNS"),
    ]),
    "fix-timezone-parse": dict(owned="api/dates.py", check="pytest -q tests/test_dates.py", minutes=4, state="running", steps=[
        ("think", "parse_when() drops the offset in '2026-03-29T01:30:00+01:00'. I will look at how it splits the string."),
        ("tool", "read_file", {"path": "api/dates.py", "start_line": 20, "end_line": 48}, "def parse_when(s):\n    return datetime.strptime(s[:19], FMT)"),
        ("tool", "run_check", {}, "FAIL 3 of 11: test_offset_kept, test_dst_gap, test_utc_z"),
        ("turn",),
        ("think", "datetime.fromisoformat handles the offset and the Z suffix on Python 3.11, so"),
    ]),
    "search-pagination": dict(owned="api/search.py", check="pytest -q tests/test_search.py", minutes=2, state="running", steps=[
        ("think", "The check asks for cursor pagination: a next_cursor field and a stable order by (score, id)."),
        ("tool", "list_dir", {"path": "api"}, "auth.py\ndates.py\nexport.py\nformats.py\nlimits.py\nsearch.py"),
    ]),
    "retry-webhooks": dict(owned="api/webhooks.py", check="pytest -q tests/test_webhooks.py", minutes=18, state="pass", steps=[
        ("turn",), ("turn",), ("turn",), ("turn",),
        ("tool", "replace_in_file", {"path": "api/webhooks.py", "old": "    send(hook)", "new": "    send_with_retry(hook, delays=(1, 4, 16))"},
         "ok: replaced 1 line with 1"),
        ("turn",), ("turn",),
        ("tool", "run_check", {}, "PASS 7 of 7"),
        ("tool", "finish", {"summary": "Webhooks retry 3 times with backoff 1, 4 and 16 s, then go to the dead-letter table."}, "Verified: the check passes"),
    ]),
    "cache-invalidation": dict(owned="api/cache.py", check="pytest -q tests/test_cache.py", minutes=31, state="fail", steps=[
        ("turn",), ("turn",), ("turn",),
        ("tool", "replace_in_file", {"path": "api/cache.py", "old": "    return CACHE[key]", "new": "    return CACHE.get(key)"},
         "ok: replaced 1 line with 1"),
        ("turn",), ("turn",), ("turn",), ("turn",),
        ("tool", "run_check", {}, "FAIL 1 of 6: test_invalidate_on_price_change"),
    ]),
}
QUEUED = ["audit-log-export", "password-reset-expiry"]
BOARD = [
    {"name": "retry-webhooks", "title": "Retry failed webhooks with backoff", "status": "review", "project": "shop-api"},
    {"name": "cache-invalidation", "title": "Drop cached prices when a price changes", "status": "retry", "project": "shop-api"},
    {"name": "orders-index", "title": "Add an index for orders by customer", "status": "merged", "project": "shop-api"},
]


def events(name, job, pid, now):
    t0 = now - job["minutes"] * 60
    evs = [{"t": t0, "type": "start", "name": name, "repo": REPO, "owned": job["owned"], "check": job["check"], "pid": pid,
            "effort": "medium", "max_turns": 80, "max_min": 45, "brief": f"Make `{job['check']}` pass. Edit only {job['owned']}."},
           {"t": t0 + 20, "type": "baseline", "ok": False, "out": "FAIL (before any change)"},
           {"t": t0 + 25, "type": "turn", "n": 1, "elapsed_min": 0}]
    n, steps = 1, job["steps"]
    span = (now - 5 - (t0 + 30)) / max(len(steps), 1)
    for i, s in enumerate(steps):
        t = t0 + 30 + i * span
        if s[0] == "think":
            evs += [{"t": t, "type": "delta", "kind": "reasoning", "text": s[1]}]
        elif s[0] == "tool":
            evs += [{"t": t, "type": "tool", "name": s[1], "args": s[2], "result": s[3]},
                    {"t": t + 1, "type": "usage", "completion": 180 + 37 * i, "secs": 2.4}]
        else:
            n += 1; evs.append({"t": t, "type": "turn", "n": n, "elapsed_min": round((t - t0) / 60, 1)})
    if job["state"] != "running":
        evs.append({"t": now - 60, "type": "end", "status": job["state"], "turns": n + 20, "minutes": job["minutes"],
                    "completion_tokens": 21400, "diffstat": [" 1 file changed, 24 insertions(+), 3 deletions(-)"],
                    "branch": f"gatehouse/{name}"})
    return evs


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--screenshots", metavar="DIR", help="write watch-dark.png and watch-light.png here, then exit")
    ap.add_argument("--port", type=int, default=0)
    a = ap.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))   # clean up on kill as on Ctrl+C

    home = pathlib.Path(tempfile.mkdtemp(prefix="gatehouse-demo-"))
    procs = []
    try:
        for d in ("live", "logs", "queue/launched"):
            (home / d).mkdir(parents=True)
        (home / "config.toml").write_text('url = "http://127.0.0.1:9/v1"\nmodel = "qwen3-coder-30b"\n')
        (home / "board.json").write_text(json.dumps(BOARD))
        now = time.time()
        for name, job in JOBS.items():
            pid = 0
            if job["state"] == "running":   # the page treats a job as running while a process with its name lives
                p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(86400)", "--name", name],
                                     start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                procs.append(p); pid = p.pid
            spec = {"name": name, "repo": REPO, "args": ["--owned", job["owned"], "--check", job["check"]], "env": {}, "requires": []}
            (home / "queue" / "launched" / f"{name}.json").write_text(json.dumps(spec))
            (home / "live" / f"{name}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events(name, job, pid, now if job["state"] == "running" else now - 900)))
        for name in QUEUED:
            spec = {"name": name, "repo": REPO, "args": ["--owned", "api/x.py", "--check", "pytest -q"], "env": {}, "requires": []}
            (home / "queue" / f"{name}.json").write_text(json.dumps(spec))

        port = a.port or free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GATEHOUSE_")}
        env.update(GATEHOUSE_HOME=str(home), PYTHONPATH=str(ROOT))
        server = subprocess.Popen([sys.executable, "-m", "gatehouse.watch", "--port", str(port)], env=env, cwd=str(ROOT))
        procs.append(server)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close(); break
            except OSError:
                time.sleep(0.1)
        url = f"http://127.0.0.1:{port}/"
        if not a.screenshots:
            print(f"Gatehouse demo: {url}  (Ctrl+C to stop)")
            server.wait()
            return
        sys.path.insert(0, str(ROOT))
        from tests.harness.cdp import Browser
        out = pathlib.Path(a.screenshots); out.mkdir(parents=True, exist_ok=True)
        with Browser() as b:
            for theme in ("dark", "light"):
                b.open(url)
                b.cmd("Emulation.setDeviceMetricsOverride", session=True, width=1600, height=900, deviceScaleFactor=2, mobile=False)
                b.cmd("Emulation.setEmulatedMedia", session=True, features=[{"name": "prefers-color-scheme", "value": theme}])
                b.wait("document.querySelectorAll('.pane').length >= 4")
                time.sleep(2.5)
                import base64
                png = b.cmd("Page.captureScreenshot", session=True, format="png")["data"]
                (out / f"watch-{theme}.png").write_bytes(base64.b64decode(png))
                print(out / f"watch-{theme}.png")
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            try:
                os.killpg(p.pid, signal.SIGKILL) if p is not procs[-1] else p.terminate()
            except Exception:
                pass
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    main()
