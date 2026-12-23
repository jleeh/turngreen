"""Run the test suite in parallel, one process per test class. Standard library only.

    python3 tests/parallel.py [-j N] [-v]

Every test uses its own temporary folders and free ports, so test classes can run at the same time. The output of a class
is printed only if it fails. The exit code is 0 only if every class passes.
"""
import argparse, os, re, subprocess, sys, time, unittest
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def classes():
    suite = unittest.defaultTestLoader.discover(os.path.join(ROOT, "tests"), top_level_dir=ROOT)
    out = []

    def walk(s):
        for t in s:
            if isinstance(t, unittest.TestSuite):
                walk(t)
            else:
                name = t.id().rsplit(".", 1)[0]
                if name not in out:
                    out.append(name)
    walk(suite)
    return out


def run(name):
    t0 = time.time()
    p = subprocess.run([sys.executable, "-m", "unittest", name], cwd=ROOT, capture_output=True, text=True)
    m = re.search(r"Ran (\d+) tests?", p.stderr)
    skipped = re.search(r"skipped=(\d+)", p.stderr)
    return name, p.returncode, int(m.group(1)) if m else 0, int(skipped.group(1)) if skipped else 0, time.time() - t0, p.stderr


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-j", type=int, default=max(2, min(8, (os.cpu_count() or 2))), help="parallel processes")
    ap.add_argument("-v", action="store_true", help="print the time of each class")
    a = ap.parse_args()
    t0, failed, total, skipped = time.time(), [], 0, 0
    with ThreadPoolExecutor(a.j) as ex:
        for f in as_completed([ex.submit(run, c) for c in classes()]):
            name, rc, n, sk, dt, err = f.result()
            total += n; skipped += sk
            if a.v:
                print(f"{dt:6.1f}s  {n:3d} tests  {'ok' if rc == 0 else 'FAILED'}  {name}", flush=True)
            if rc != 0:
                failed.append(name); print(f"\n===== {name} FAILED =====\n{err}", flush=True)
    print(f"\nRan {total} tests in {time.time() - t0:.0f}s with {a.j} processes"
          + (f" ({skipped} skipped)" if skipped else "") + (f". FAILED: {', '.join(failed)}" if failed else ". OK"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
