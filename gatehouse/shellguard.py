"""Shell guard: refuse recursive scans of filesystem roots and mounts (project-neutral, always on)."""
import os, pathlib, re, tempfile

SCANNERS = {"find", "du", "tree", "rg", "fd", "fdfind", "updatedb"}


def broad_scan(cmd, wt):
    """The path a recursive scan in cmd would crawl when it is a filesystem root, a mount point or a top-level folder (any path at
    most 2 levels deep outside the worktree and the temp folder, e.g. / or ~), else None. A recursive scan of such a root can run for many minutes
    (network or virtual drives are far slower) and block the run for the whole shell limit. Scans inside the worktree or of a specific deep folder (>= 3 levels) are fine."""
    import shlex as _sh
    for seg in re.split(r"\|\||&&|[;|&\n]", cmd):
        try:
            toks = _sh.split(seg)
        except ValueError:
            toks = seg.split()
        while toks and ("=" in toks[0] and not toks[0].startswith("-") or toks[0] in ("sudo", "nice", "timeout", "time", "env")):
            toks = toks[1:] if not (toks[0] == "timeout" and len(toks) > 1) else toks[2:]
        if not toks:
            continue
        tool = os.path.basename(toks[0])
        flags = [t for t in toks[1:] if t.startswith("-")]
        recursive = tool in SCANNERS or (tool in ("grep", "egrep") and any(re.match(r"-[a-zA-Z]*[rR]", f) or f in ("--recursive",
                    "--dereference-recursive") for f in flags)) or (tool == "ls" and any(re.match(r"-[a-zA-Z]*R", f) for f in flags))
        if not recursive:
            continue
        paths = [t for t in toks[1:] if t.startswith(("/", "~", "$HOME", "${HOME}"))]
        for raw in paths:
            q = os.path.normpath(os.path.expanduser(raw.replace("${HOME}", "~").replace("$HOME", "~")))
            try:
                inside = pathlib.Path(q).resolve().is_relative_to(pathlib.Path(wt).resolve())
            except Exception:
                inside = False
            try:
                in_tmp = pathlib.Path(q).resolve().is_relative_to(pathlib.Path(tempfile.gettempdir()).resolve())
            except Exception:
                in_tmp = False
            if not inside and not in_tmp and len([x for x in q.split("/") if x]) <= 2:
                return raw
    return None
