"""Release only the current worker's checkout. The branch is the durable result."""
import fcntl
import os
import pathlib
import tempfile

from gatehouse import gitsafe


def finish(cfg, wt, repo, gitdir, branch, summary, lock, keep=False, links=None):
    """Called after committing, before publishing the end event. A cleanup failure must not change the verdict."""
    if not cfg.cleanup_worktrees:
        return
    if keep or "commit_error" in summary or summary["status"] not in ("pass", "fail", "already_passes"):
        summary["cleanup"] = "kept by request" if keep else "kept incomplete job"
        return
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            summary["cleanup"] = _remove(cfg, wt, repo, gitdir, branch, summary, links or {})
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    except (OSError, ValueError, RuntimeError) as exc:
        summary["cleanup"] = f"kept after cleanup error: {str(exc)[:200]}"


def _remove(cfg, wt, repo, gitdir, branch, summary, links):
    home = pathlib.Path(cfg.home)
    if (wt.parent != home / "wt" or wt.is_symlink() or wt.parent.is_symlink()
            or gitsafe.worktree_gitdir(wt, repo) != str(gitdir)):
        return "kept unverified checkout"
    if (gitdir / "locked").exists():
        return "kept locked checkout"

    def git(*args):
        return gitsafe.run(args, cwd=wt, gitdir=gitdir, worktree=wt)

    rc, head = git("symbolic-ref", "-q", "HEAD")
    if rc or head.strip() != "refs/heads/" + branch:
        return "kept unexpected branch"
    rc, commit = git("rev-parse", "--verify", "HEAD^{commit}")
    if rc:
        return "kept missing commit"
    summary["commit"] = commit.strip()

    # `git worktree remove` below refuses a checkout with submodules, so skipping their content here cannot lose files.
    # Git removes ignored files even without --force. Only explicitly configured
    # ignored paths may be discarded. Any other unknown file protects the checkout.
    rc, changes = git("status", "--porcelain=v1", "-z", "--ignored=matching",
                      "--untracked-files=all", gitsafe.NO_NESTED)
    if rc or "\ufffd" in changes or (changes and not changes.endswith("\0")):
        return "kept unreadable status"
    outputs = set(cfg.scratch + cfg.cleanup_archive)
    move, unlink = [], []
    for row in changes.split("\0"):
        if not row:
            continue
        path = row[3:].rstrip("/")
        src = wt / path
        if row.startswith(("?? ", "!! ")) and path in links and src.is_symlink():
            if src.parent.resolve() != (wt.resolve() / path).parent or os.readlink(src) != links[path]:
                return "kept changed dependency link"
            unlink.append(src)
            continue
        if not row.startswith(("!! ", "?? ")):
            return "kept local changes"
        if not any(path == d or path.startswith(d + "/") for d in outputs):
            if row.startswith("!! ") and path in cfg.cleanup_discard_ignored:
                # Git can collapse an ignored directory into one entry, hiding a
                # more specific report that the deployment asked us to keep.
                if any(d.startswith(path + "/") for d in outputs):
                    return "kept overlapping output paths"
                continue
            return "kept local changes"
        if (not path or src.is_symlink() or src.resolve() != wt.resolve() / path
                or not src.resolve().is_relative_to(wt.resolve())):
            return "kept unsafe output path"
        move.append(path)

    if move:
        folder = home / "artifacts"
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink():
            return "kept unsafe archive path"
        archive = pathlib.Path(tempfile.mkdtemp(dir=folder, prefix=wt.name + "-"))
        summary["artifacts"] = str(archive)
        for path in move:
            dest = archive / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            (wt / path).rename(dest)

    for src in unlink:
        src.unlink()  # Gatehouse created this link. Never follow it to the live repository.
    rc, _ = gitsafe.run(["worktree", "remove", str(wt.absolute())], cwd=repo)
    return "kept by git" if rc else "removed"
