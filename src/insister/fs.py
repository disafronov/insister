"""Filesystem helpers for safe atomic document publication."""

from __future__ import annotations

import contextlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path


def fsync_path(path: Path) -> None:
    """Best-effort fsync for a file or directory path."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass
class PreparedAtomicText:
    """A fully prepared temporary file ready for atomic replacement.

    The temporary file has been written, flushed, fsynced, and had permissions
    and ownership applied. Committing performs only the atomic replace and a
    best-effort directory fsync, minimizing the race window before publication.
    """

    path: Path
    tmp_path: Path

    def commit(self) -> None:
        """Atomically replace the destination with the prepared temp file."""
        os.replace(self.tmp_path, self.path)
        # Best-effort directory fsync for durability.
        with contextlib.suppress(OSError):
            fsync_path(self.path.parent)

    def discard(self) -> None:
        """Remove the prepared temp file if it still exists."""
        with contextlib.suppress(OSError):
            self.tmp_path.unlink(missing_ok=True)


def prepare_atomic_text(path: Path, content: str, *, encoding: str = "utf-8") -> PreparedAtomicText:
    """Prepare text for atomic publication without replacing the destination.

    The content is written to a temporary file in the destination directory,
    flushed, fsynced, and then chmod/chown are applied to match the destination.
    Call :meth:`PreparedAtomicText.commit` to publish atomically, or
    :meth:`PreparedAtomicText.discard` to clean up on failure.
    """
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)

    existing_mode: int | None = None
    existing_uid: int | None = None
    existing_gid: int | None = None
    try:
        st = path.stat()
        existing_mode = st.st_mode & 0o7777
        existing_uid = st.st_uid
        existing_gid = st.st_gid
    except FileNotFoundError:
        # Secure default for new projection files (may contain sensitive values).
        # Shared-volume deployments should run Insister/app under the same UID/GID.
        existing_mode = 0o600

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(directory))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())

        if existing_mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, existing_mode)

        if existing_uid is not None and existing_gid is not None:
            with contextlib.suppress(OSError):
                os.chown(tmp_path, existing_uid, existing_gid)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise

    return PreparedAtomicText(path=path, tmp_path=tmp_path)


def atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    """Atomically write text to ``path``.

    The content is written to a temporary file in the destination directory,
    flushed, fsynced, and then atomically replaces the destination.

    Existing file permissions and ownership are preserved where supported.
    """
    prepared = prepare_atomic_text(path, content, encoding=encoding)
    try:
        prepared.commit()
    except Exception:
        prepared.discard()
        raise
