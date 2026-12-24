"""git in a worktree that the model can write.

The model can change any file in its worktree, the `.git` file included (the sandbox makes it read-only, but a worktree from
an older run, or a looser setup, can still hold a changed one). A `.git` that points at a git folder the model made can set
core.fsmonitor or hooks, and then every git command run there executes model code with the user's rights. So:

  - worktree_gitdir() accepts a `.git` only if it points into <repo>/.git/worktrees/ and that folder points back to it.
  - run() gives git the git folder and the work tree explicitly, turns off fsmonitor, hooks and the pager,
    and stops reading after `limit` bytes of output.
  - A repository nested in the worktree has its own config, which can name a filter command. Git runs that filter when it looks
    for changes inside a submodule. The -c options above do not stop it. So commands that compare the worktree get NO_NESTED,
    and the worker empties populated_gitlinks() before `git add` and `git commit`, which have no such option.
"""
import os, pathlib, selectors, signal, subprocess, time

SAFE = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.untrackedCache=false",
        "-c", "submodule.recurse=false", "--no-pager"]
NO_NESTED = "--ignore-submodules=dirty"   # still reports another submodule commit, but never runs git inside the submodule


def worktree_gitdir(wt, repo):
    """The real git folder of the worktree `wt` of `repo`, or None if its .git was changed."""
    f = pathlib.Path(wt) / ".git"
    try:
        if f.is_symlink() or not f.is_file():
            return None
        txt = f.read_text()[:4096].strip()
        if not txt.startswith("gitdir:"):
            return None
        gd = os.path.realpath(os.path.join(str(wt), txt[len("gitdir:"):].strip()))
        common = os.path.realpath(os.path.join(str(repo), ".git"))
        if not gd.startswith(os.path.join(common, "worktrees") + os.sep):
            return None
        back = (pathlib.Path(gd) / "gitdir").read_text().strip()
        if os.path.realpath(back) != os.path.realpath(str(f)):
            return None
        return gd
    except OSError:
        return None


def populated_gitlinks(index, wt):
    """Submodule paths that hold a repository, from the bytes of `git ls-files -s -z` (it reads the index only)."""
    paths = [os.fsdecode(row.partition(b"\t")[2]) for row in index.split(b"\0") if row.startswith(b"160000 ")]
    return [p for p in paths if os.path.lexists(os.path.join(str(wt), p, ".git"))]


def run(args, cwd, gitdir=None, worktree=None, limit=4_000_000, timeout=120):
    """(returncode, text) of `git <args>`, with at most `limit` bytes of output. The process is stopped at the limit."""
    argv = ["git"] + ([f"--git-dir={gitdir}"] if gitdir else []) + ([f"--work-tree={worktree}"] if worktree else []) + SAFE + list(args)
    p = subprocess.Popen(argv, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    chunks, n = [], 0
    deadline = time.monotonic() + timeout
    try:
        # A blocking read can outlive wait(timeout), holding the worktree lock
        # indefinitely. Apply one deadline to reading the pipe and reaping Git.
        with selectors.DefaultSelector() as selector:
            selector.register(p.stdout, selectors.EVENT_READ)
            while n < limit:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise subprocess.TimeoutExpired(argv, timeout)
                b = os.read(p.stdout.fileno(), min(65536, limit - n))
                if not b:
                    break
                chunks.append(b)
                n += len(b)
        if n < limit:
            p.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return 124, "(git timed out)"
    finally:
        p.stdout.close()
        if p.returncode is None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait()
    out = b"".join(chunks).decode("utf-8", errors="replace")
    if n >= limit:
        out += f"\n... (output cut at {limit} bytes)\n"
    return p.returncode, out


def read_regular(path, root, limit=1_000_000):
    """The text of a regular file inside `root` (symlinks resolved), at most `limit` bytes. None for anything else."""
    try:
        real = os.path.realpath(path)
        rr = os.path.realpath(str(root))
        if not (real == rr or real.startswith(rr + os.sep)):
            return None
        st = os.stat(real)
        import stat as _st
        if not _st.S_ISREG(st.st_mode):
            return None
        with open(real, "rb") as f:
            data = f.read(limit + 1)
    except OSError:
        return None
    txt = data[:limit].decode("utf-8", errors="replace")
    return txt + (f"\n... (file cut at {limit} bytes)\n" if len(data) > limit else "")
