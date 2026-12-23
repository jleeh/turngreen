"""`gatehouse <command> [args]`: one entry point for the modules of the package. Each module also runs as `python3 -m gatehouse.<module>`."""
import runpy, sys

from gatehouse import __version__

COMMANDS = {
    "jobs":     ("gatehouse.jobs",     "delegate / status / list / wait / diff / hint / cancel / retry jobs"),
    "dispatch": ("gatehouse.dispatch", "the scheduler: launch queued jobs as slots free up"),
    "watch":    ("gatehouse.watch",    "the watch page and the /v1 HTTP API (127.0.0.1 by default)"),
    "mcp":      ("gatehouse.mcp",      "the MCP server (stdio) for a lead agent"),
    "worker":   ("gatehouse.worker",   "run one job in a worktree (normally started by the dispatcher)"),
    "sandbox":  ("gatehouse.sandbox",  "run a command in a repo's sandbox profile"),
    "health":   ("gatehouse.health",   "print health flags of running jobs"),
}


def usage():
    width = max(map(len, COMMANDS))
    return "usage: gatehouse <command> [args]\n\ncommands:\n" + "\n".join(
        f"  {n:<{width}}  {d}" for n, (_, d) in COMMANDS.items()) + "\n\n`gatehouse <command> --help` for a command's options."


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(usage()); return 0
    if argv[0] in ("-V", "--version"):
        print(f"gatehouse {__version__}"); return 0
    if argv[0] not in COMMANDS:
        print(f"gatehouse: unknown command {argv[0]!r}\n\n{usage()}", file=sys.stderr); return 2
    sys.argv = [f"gatehouse {argv[0]}"] + argv[1:]
    runpy.run_module(COMMANDS[argv[0]][0], run_name="__main__", alter_sys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
