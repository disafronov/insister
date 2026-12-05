"""Filesystem helpers for safe atomic document publication."""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path


def fsync_path(path: Path) -> None:
    """Best-effort fsync for a file or directory path."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    """Atomically write text to ``path``.

    The content is written to a temporary file in the destination directory,
    flushed, fsynced, and then atomically replaces the destination.

    Existing file permissions and ownership are preserved where supported.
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
        # New projection files default to owner/group-readable (not world-writable).
        # Shared-volume deployments should still prefer same UID/GID or fsGroup.
        existing_mode = 0o0644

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

        os.replace(tmp_path, path)

        # Best-effort directory fsync for durability.
        with contextlib.suppress(OSError):
            fsync_path(directory)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
