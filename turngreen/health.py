#!/usr/bin/env python3
"""Run health for the lead. It prints one line for each NEWLY unhealthy run and exits 1 if there is any. It remembers seen runs in <home>/health_seen.
Flags (thresholds and patterns come from the [health] table of the config):
  idle: at least idle_turns turns and fewer than idle_edits edits.
  flat: the `progress` numbers of finished checks stay the same for flat_min minutes, over at least flat_checks checks.
  long: the run lasts at least long_min.
  bad: the last 2 finished checks both match `bad`."""
import json, os, re, time, glob, pathlib
from turngreen.config import ensure_home, load

_CFG = None


def _health_cfg():
    global _CFG
    if _CFG is None:
        _CFG = load().health
    return _CFG


def flags(events, now=None, cfg=None):
    """The health flags for the event list of one run (events[0] is its start event). It only reads the config, once."""
    c = cfg or _health_cfg()
    NUM = re.compile(f"(?:{c['progress']})"); BAD = c["bad"]
    if now is None:
        now = time.time()
    if not events:
        return []
    t0 = events[0]["t"]
    turns = max([e["n"] for e in events if e["type"] == "turn"] or [0])
    edits = sum(1 for e in events if e["type"] == "tool" and e["name"] in ("replace_in_file", "write_file") and str(e.get("result", "")).startswith("ok"))
    checks = [(e["t"], str(e.get("result", ""))) for e in events if e["type"] == "tool" and e["name"] in ("run_check", "finish") and not str(e.get("result", "")).startswith("NOT RUN")]
    out = []
    if turns >= c["idle_turns"] and edits < c["idle_edits"]:
        out.append(f"idle: {turns} turns, {edits} edits")
    win = c["flat_min"] * 60
    recent = [x for x in checks if now - x[0] <= win]
    if len(recent) >= c["flat_checks"] and now - t0 > win:
        sig = lambda r: tuple(NUM.findall(" ".join(l for l in r.splitlines() if "FAIL" in l or "target" in l or "evaluated" in l))[:12])
        older = [x for x in checks if x[0] < now - win]
        previous = sig(older[-1][1]) if older else ()
        if previous and recent and all(sig(result) == previous for _, result in recent):
            out.append(f"flat: target numbers unchanged for {c['flat_min']} min")
    if now - t0 >= c["long_min"] * 60:
        out.append(f"long: running {int((now - t0) / 60)} min")
    bad = [x for x in checks[-2:] if re.search(BAD, x[1])]
    if len(checks) >= 2 and len(bad) == 2:
        matches = {m.group() for _, result in bad for m in re.finditer(BAD, result)}
        out.append("bad: last 2 checks " + ", ".join(sorted(matches)[:4]))
    return out


def main():
    CFG = load()
    L = pathlib.Path(CFG.home) / "live"
    SEEN = ensure_home(CFG.home) / "health_seen"
    seen = set(SEEN.read_text().split()) if SEEN.exists() else set()
    from turngreen.jobs import _is_worker      # a run is alive if the pid of its start event is the worker process of that job
    now = time.time()
    out = []
    for f in glob.glob(str(L / "*.jsonl")):
        name = os.path.basename(f)[:-6]
        ev = []
        try:
            with open(f, "rb") as log:
                for line in log:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue  # a worker can be in the middle of writing a line
                    if isinstance(event, dict) and event.get("type") in ("start", "turn", "tool", "end"):
                        ev.append(event)
        except FileNotFoundError:
            continue
        if not ev or any(e["type"] == "end" for e in ev) or not _is_worker(ev[0].get("pid", 0), name):
            continue
        try:
            current = flags(ev, now, CFG.health)
        except (KeyError, TypeError, ValueError):
            continue
        for fl in current:
            key = f"{name}:{fl.split(':')[0]}"
            if key not in seen:
                seen.add(key); out.append(f"{name}: {fl}")
    SEEN.write_text("\n".join(sorted(seen)))
    print("\n".join(out))
    raise SystemExit(1 if out else 0)


if __name__ == "__main__":
    main()
