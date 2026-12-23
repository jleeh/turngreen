"""A small headless Chrome driver. It uses the DevTools pipe (--remote-debugging-pipe) and only the standard library. It never shows a window.

    with Browser() as b:            # raises unittest.SkipTest if no headless Chrome is installed
        b.open("http://127.0.0.1:8777/")
        b.wait("document.querySelectorAll('.run').length > 0")
        b.js("document.querySelector('[data-act=hint]').click()")
"""
import glob, json, os, shutil, subprocess, tempfile, time, unittest


def find_chrome():
    env = os.environ.get("GATEHOUSE_CHROME")
    if env:
        return env
    # Use full Chromium or Chrome builds only. chrome-headless-shell does not answer on --remote-debugging-pipe.
    builds = sorted(glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome")))
    if builds:
        return builds[-1]
    for app in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/Applications/Chromium.app/Contents/MacOS/Chromium"):
        if os.path.exists(app):   # macOS
            return app
    for n in ("chromium", "chromium-browser", "google-chrome"):
        p = shutil.which(n)
        if p:
            return p
    return None


class Browser:
    def __init__(self):
        exe = find_chrome()
        if os.environ.get("GATEHOUSE_SKIP_BROWSER"):
            raise unittest.SkipTest("GATEHOUSE_SKIP_BROWSER is set")
        if not exe:
            raise unittest.SkipTest("no headless Chrome found (set GATEHOUSE_CHROME)")
        # a cold Chrome on a busy CI runner can need more than 20 s to answer. Wait longer, and start it again once
        for attempt in (1, 2):
            try:
                self._launch(exe); return
            except (TimeoutError, RuntimeError, BrokenPipeError):   # BrokenPipeError: Chrome exited at once
                self.close()
                if attempt == 2:
                    raise

    def _launch(self, exe):
        self.profile = tempfile.mkdtemp(prefix="gatehouse-chrome-")
        r1, w1 = os.pipe()   # we write to chrome fd 3
        r2, w2 = os.pipe()   # chrome fd 4 is what we read
        args = [exe, "--headless=new", "--remote-debugging-pipe",
                "--no-first-run", "--no-default-browser-check", "--disable-gpu", "--no-sandbox",
                f"--user-data-dir={self.profile}", "about:blank"]

        # Chrome reads commands on fd 3 and writes replies on fd 4. posix_spawn maps our pipe ends to those numbers.
        quiet = not os.environ.get("CDP_DEBUG")
        acts = [(os.POSIX_SPAWN_DUP2, r1, 3), (os.POSIX_SPAWN_DUP2, w2, 4),
                (os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0), (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0)]
        if quiet:
            acts.append((os.POSIX_SPAWN_OPEN, 2, os.devnull, os.O_WRONLY, 0))
        self.pid = os.posix_spawn(exe, args, os.environ, file_actions=acts, setsid=True)
        os.close(r1); os.close(w2)
        self.w, self.r = w1, r2
        self.buf = b""; self.id = 0; self.events = []
        tid = self.cmd("Target.createTarget", timeout=45, url="about:blank")["targetId"]
        self.sid = self.cmd("Target.attachToTarget", targetId=tid, flatten=True)["sessionId"]
        self.cmd("Page.enable", session=True); self.cmd("Runtime.enable", session=True)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def close(self):
        try:
            os.killpg(self.pid, 9); os.waitpid(self.pid, 0)
        except Exception:
            pass
        for fd in (self.w, self.r):
            try:
                os.close(fd)
            except OSError:
                pass
        shutil.rmtree(self.profile, ignore_errors=True)

    def _read_msg(self, deadline):
        import select
        while b"\0" not in self.buf:
            left = deadline - time.time()
            if left <= 0:
                raise TimeoutError("no reply from Chrome")
            if select.select([self.r], [], [], left)[0]:
                chunk = os.read(self.r, 1 << 20)
                if not chunk:
                    raise RuntimeError("Chrome exited")
                self.buf += chunk
        msg, self.buf = self.buf.split(b"\0", 1)
        return json.loads(msg)

    def cmd(self, method, session=False, timeout=20, **params):
        self.id += 1
        m = {"id": self.id, "method": method, "params": params}
        if session:
            m["sessionId"] = self.sid
        os.write(self.w, json.dumps(m).encode() + b"\0")
        deadline = time.time() + timeout
        while True:
            r = self._read_msg(deadline)
            if r.get("id") == self.id:
                if "error" in r:
                    raise RuntimeError(f"{method}: {r['error']}")
                return r.get("result", {})
            self.events.append(r)

    def open(self, url):
        self.cmd("Page.navigate", session=True, url=url)
        self.wait("document.readyState === 'complete'")

    def js(self, expr):
        """Evaluate an expression and return its JSON value. Promises are awaited. A page exception raises an error."""
        r = self.cmd("Runtime.evaluate", session=True, expression=expr, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in r:
            raise RuntimeError("page JS error: " + json.dumps(r["exceptionDetails"])[:800])
        return r["result"].get("value")

    def wait(self, expr, timeout=15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.js(f"!!({expr})"):
                    return
            except RuntimeError:
                pass
            time.sleep(0.1)
        raise AssertionError(f"timed out waiting for: {expr}")

    def console_errors(self):
        return [e for e in self.events if e.get("method") == "Runtime.exceptionThrown"]
