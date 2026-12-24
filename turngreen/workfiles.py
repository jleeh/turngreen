"""Host-side worker file operations. Only explicit live links extend the read boundary."""
import contextlib
import os
from pathlib import Path
import secrets
import shutil
import stat


MAX_READ = 20_000_000


def relative(path, root):
    rel = path.relative_to(root)
    if ".." in rel.parts or any(part.casefold() == ".git" for part in rel.parts):
        raise ValueError("invalid worktree path")
    return rel


@contextlib.contextmanager
def parent(root, rel, create=False):
    """Pin each directory before opening the next component. Never descend through links."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in rel.parts[:-1]:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


class WorkFiles:
    def __init__(self, wt, repo):
        self.wt = wt
        self.root = wt.resolve()
        self.repo = repo.resolve()
        self.links = {}
        self._read_roots = {}

    def link(self, name):
        rel = relative(self.wt / name, self.wt)
        target = self.repo / rel
        if not rel.parts or not target.exists() or os.path.lexists(self.wt / rel):
            return
        resolved = target.resolve(strict=True)
        relative(resolved, self.repo)
        with parent(self.root, rel) as fd:
            os.symlink(target, rel.name, dir_fd=fd)
        self.links[str(rel)] = str(target)
        self._read_roots[rel] = resolved

    def resolve_read(self, path):
        rel = relative(path, self.wt)
        real = Path(os.path.realpath(path))
        if real.is_relative_to(self.root):
            return self.root, relative(real, self.root)
        for name, target in self._read_roots.items():
            if rel.is_relative_to(name) and real.is_relative_to(target):
                return self.repo, relative(real, self.repo)
        raise ValueError("path outside the worktree and its declared links")

    def read(self, path):
        root, rel = self.resolve_read(path)
        with parent(root, rel) as fd:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
            with os.fdopen(os.open(rel.name, flags, dir_fd=fd), "rb") as f:
                info = os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError(f"not a regular file: {rel.name}")
                if info.st_size <= MAX_READ:
                    data = f.read(MAX_READ + 1)
                    if len(data) <= MAX_READ:
                        return data
                raise ValueError(f"file too large: {rel.name}")

    def remove(self, path):
        """Apply the write boundary to cleanup too, then prune empty folders."""
        rel = relative(path, self.wt)
        if not rel.parts:
            raise ValueError("cannot remove the worktree root")
        try:
            with parent(self.root, rel) as fd:
                info = os.stat(rel.name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    shutil.rmtree(rel.name, dir_fd=fd)
                else:
                    os.unlink(rel.name, dir_fd=fd)
        except (FileNotFoundError, NotADirectoryError):
            return
        for folder in rel.parents:
            if not folder.parts:
                break
            try:
                with parent(self.root, folder) as fd:
                    os.rmdir(folder.name, dir_fd=fd)
            except OSError:
                break

    def write(self, path, data):
        """Replace a directory entry atomically so another name for the old inode stays untouched."""
        rel = relative(path, self.wt)
        with parent(self.root, rel, create=True) as fd:
            mode = 0o644
            try:
                old = os.stat(rel.name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISREG(old.st_mode):
                    mode = old.st_mode & 0o777
            except FileNotFoundError:
                pass
            tmp = ".turngreen-" + secrets.token_hex(16)
            out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode, dir_fd=fd)
            try:
                with os.fdopen(out, "wb") as f:
                    f.write(data)
                os.replace(tmp, rel.name, src_dir_fd=fd, dst_dir_fd=fd)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp, dir_fd=fd)
