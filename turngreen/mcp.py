#!/usr/bin/env python3
"""Turngreen MCP server (stdio, newline-delimited JSON-RPC 2.0)."""
import json
import math
import sys

import turngreen.jobs as jobs
from turngreen import __version__

PROTO = "2025-06-18"

TOOLS = [
    ("delegate",
     "Hand a bounded coding task to a worker model. Turngreen makes a git worktree on branch <prefix><name>, checks that `check` (a shell command run in the repo root, exit 0 = done) FAILS first, lets the worker edit only the comma-separated `owned` files, re-runs the check and every `guards` command (they must not newly fail versus the base commit), and commits on pass. You review with diff and merge yourself. Write `brief` as a complete spec: goal, constraints, where to look. extra_args go to the worker verbatim (e.g. [\"--max-turns\", \"40\"], [\"--require-exports\", \"a.py:f\"]). `requires` paths must exist before the job launches (chain jobs on merged files). Returns the job's status; then use wait.",
     {"type": "object",
      "properties": {
          "name": {"type": "string"},
          "repo": {"type": "string"},
          "owned": {"type": "string"},
          "check": {"type": "string"},
          "brief": {"type": "string"},
          "guards": {"type": "array", "items": {"type": "string"}},
          "requires": {"type": "array", "items": {"type": "string"}},
          "env": {"type": "object"},
          "extra_args": {"type": "array", "items": {"type": "string"}}},
      "required": ["name", "repo", "owned", "check", "brief"]}),
    ("status",
     "One job's state: waiting (a requires path is missing), queued, starting, running, or finished: pass, fail, setup_error, already_passes (the check passed before any work: fix the check), cancelled, lost (died without a summary). Finished jobs carry the worker's summary (turns, tokens, minutes, guard results).",
     {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}),
    ("list",
     "Every job Turngreen knows (queued, launched and cancelled) with its state. Use it for an overview or to find a job name.",
     {"type": "object", "properties": {}, "required": []}),
    ("wait",
     "Block until the FIRST of `names` is finished (pass, fail, setup_error, already_passes, cancelled, lost) and return its status, or {\"timeout\": true} after `timeout` seconds (max 600; call again to keep waiting). Already-finished jobs return at once, so remove a name once you have handled it.",
     {"type": "object",
      "properties": {"names": {"type": "array", "items": {"type": "string"}},
                     "timeout": {"type": "number"}},
      "required": ["names"]}),
    ("diff",
     "Review the worker's commit, including work in progress from a failed run, and remaining edits from unfinished jobs. Read it before merging.",
     {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}),
    ("hint",
     "Send the running worker a note: it is delivered to the model on its next turn (a note sent before launch arrives on turn 1). Use it to steer a run that is stuck or heading the wrong way, without restarting it.",
     {"type": "object",
      "properties": {"name": {"type": "string"}, "text": {"type": "string"}},
      "required": ["name", "text"]}),
    ("cancel",
     "Stop a queued or running job (its process group is terminated; a queued spec never launches). The worktree is kept for diff. Finished jobs cannot be cancelled.",
     {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}),
    ("retry",
     "Queue a new attempt of a finished job as <name>-r2, -r3, ... with the same spec and the original brief plus your `feedback` (say what was wrong and what to do instead). Starts from the base again, not from the failed worktree.",
     {"type": "object",
      "properties": {"name": {"type": "string"}, "feedback": {"type": "string"}},
      "required": ["name", "feedback"]}),
]


def _call(name, args):
    if not isinstance(args, dict):
        raise jobs.JobError("arguments must be an object")
    if name == "delegate":
        out = jobs.delegate(args.get("name"), args.get("repo"), args.get("owned"), args.get("check"),
                            brief=args.get("brief"), guards=args.get("guards", ()),
                            requires=args.get("requires", ()), env=args.get("env"),
                            extra_args=args.get("extra_args", ()))
        return out, False
    if name == "status":
        return jobs.status(args["name"]), False
    if name == "list":
        return {"jobs": jobs.list_jobs()}, False
    if name == "wait":
        names = args.get("names")
        if not isinstance(names, list):
            raise jobs.JobError("names must be a list of job names")
        timeout = args.get("timeout", 600)
        if type(timeout) not in (float, int) or not math.isfinite(timeout) or timeout < 0:
            raise jobs.JobError("timeout must be a finite non-negative number")
        out = jobs.wait(names, timeout=min(timeout, 600))
        if out is None:
            return {"timeout": True}, False
        return out, False
    if name == "diff":
        return jobs.diff(args["name"]), False
    if name == "hint":
        return jobs.hint(args["name"], args.get("text", "")), False
    if name == "cancel":
        return jobs.cancel(args["name"]), False
    if name == "retry":
        return jobs.retry(args["name"], args.get("feedback")), False
    raise jobs.JobError(f"unknown tool: {name}")


def _respond(msg):
    out = sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def _error(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def handle(req):
    method = req.get("method")
    id_ = req.get("id")
    notify = "id" not in req
    if "params" in req and not isinstance(req["params"], dict):
        return None if notify else _error(id_, -32602, "params must be an object")
    if method == "initialize":
        if notify:
            return None
        params = req.get("params") or {}
        pv = params.get("protocolVersion") or PROTO
        return {"jsonrpc": "2.0", "id": id_,
                "result": {"protocolVersion": pv, "capabilities": {"tools": {}},
                           "serverInfo": {"name": "turngreen", "version": __version__}}}
    if method == "ping":
        if notify:
            return None
        return {"jsonrpc": "2.0", "id": id_, "result": {}}
    if method == "tools/list":
        if notify:
            return None
        tools = [{"name": n, "description": d, "inputSchema": s} for n, d, s in TOOLS]
        return {"jsonrpc": "2.0", "id": id_, "result": {"tools": tools}}
    if method == "tools/call":
        if notify:
            return None
        params = req.get("params") or {}
        tname = params.get("name")
        args = params.get("arguments", {})
        try:
            result, is_error = _call(tname, args)
            return {"jsonrpc": "2.0", "id": id_,
                    "result": {"content": [{"type": "text", "text": json.dumps(result)}], "isError": is_error}}
        except jobs.JobError as e:
            return {"jsonrpc": "2.0", "id": id_,
                    "result": {"content": [{"type": "text", "text": json.dumps({"error": str(e)})}], "isError": True}}
        except Exception as e:
            return {"jsonrpc": "2.0", "id": id_,
                    "result": {"content": [{"type": "text", "text": json.dumps({"error": str(e)})}], "isError": True}}
    # notifications: no response
    if notify:
        return None
    return _error(id_, -32601, f"unknown method: {method}")


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            _respond(_error(None, -32700, "parse error")); continue
        if not isinstance(req, dict):
            _respond(_error(None, -32600, "invalid request")); continue
        try:
            resp = handle(req)
        except Exception as e:
            resp = _error(req.get("id"), -32603, str(e)) if "id" in req else None
        if resp is not None:
            _respond(resp)


if __name__ == "__main__":
    main()
