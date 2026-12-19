"""Filesystem primitives shared by install, replacement and uninstall."""

from __future__ import annotations

import errno
import fcntl
import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .appimage import sha256_file
from .paths import STATE_DIR


def present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def atomic_bytes(path: Path, data: bytes, mode: int) -> None:
    """Write a complete regular file before exchanging the directory entry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".appimagectl-", suffix=".tmp")
    staged = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def move_binary(source: Path, target: Path, sha256: str) -> None:
    """Publish without clobbering a destination, including across filesystems."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, target, follow_symlinks=False)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".appimagectl-move-") as td:
            staged = Path(td) / "binary"
            shutil.copy2(source, staged)
            if sha256_file(staged) != sha256:
                raise OSError(f"copy verification failed while moving {source}") from exc
            os.link(staged, target)
    try:
        source.unlink()
    except OSError:
        target.unlink()  # a newly published link/copy; the source still exists
        raise


@contextmanager
def writer(dry_run: bool) -> Iterator[None]:
    """Serialize cooperating writers. A preview must not create a lock file."""
    if dry_run:
        yield
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock = STATE_DIR / "mutation.lock"
    fd = os.open(lock, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("mutation lock is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


class Rollback:
    """Undo completed steps on ordinary exceptions; not a power-loss journal."""

    def __init__(self) -> None:
        self._undo: list[tuple[Callable, tuple]] = []

    def remember(self, fn: Callable, *args) -> None:
        self._undo.append((fn, args))

    def snapshot(self, path: Path) -> None:
        if present(path):
            self.remember(atomic_bytes, path, path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
        else:
            self.remember(path.unlink, True)

    def __enter__(self) -> Rollback:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if exc is None:
            return
        errors = []
        for undo, args in reversed(self._undo):
            try:
                undo(*args)
            except OSError as rollback_error:
                errors.append(str(rollback_error))
        if errors:
            raise OSError(f"{exc}; rollback incomplete: {'; '.join(errors)}") from exc
