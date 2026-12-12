"""Filesystem helpers for safe atomic document publication."""

from __future__ import annotations

import contextlib
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

# Temp files younger than this are left alone: another process may be
# publishing, and a killed process leaves its file behind only on restart.
STALE_TEMP_AGE_SECONDS = 3600.0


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

    The temporary file has been written, flushed, given the destination mode
    and ownership (verified), and fsynced. Committing performs only the atomic
    replace and a best-effort directory fsync, minimizing the race window
    before publication.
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


def _destination_attributes(path: Path) -> tuple[int | None, int | None, int | None]:
    """Return the mode and ownership that a replacement must preserve."""
    try:
        st = path.stat()
    except FileNotFoundError:
        # Secure default for new projection files (may contain sensitive values).
        # Shared-volume deployments should run Insister/app under the same UID/GID.
        return 0o600, None, None
    return st.st_mode & 0o7777, st.st_uid, st.st_gid


def _apply_attributes(path: Path, *, mode: int | None, uid: int | None, gid: int | None) -> None:
    """Apply mode and ownership, then verify that they were preserved.

    Failures are tolerated only when the resulting file already has the
    required attributes (for example, an unprivileged chown to the current
    owner). Otherwise publication must not replace the existing file.
    """
    if uid is not None and gid is not None:
        with contextlib.suppress(OSError):
            os.chown(path, uid, gid)
    if mode is not None:
        # chmod must come after chown: a successful chown clears setuid/setgid.
        with contextlib.suppress(OSError):
            os.chmod(path, mode)

    st = path.stat()
    actual_mode = st.st_mode & 0o7777
    problems: list[str] = []
    if mode is not None and actual_mode != mode:
        problems.append(f"mode {oct(actual_mode)} (wanted {oct(mode)})")
    if uid is not None and st.st_uid != uid:
        problems.append(f"uid {st.st_uid} (wanted {uid})")
    if gid is not None and st.st_gid != gid:
        problems.append(f"gid {st.st_gid} (wanted {gid})")
    if problems:
        raise OSError(f"Cannot preserve attributes for {path}: {', '.join(problems)}")


def prepare_atomic_text(path: Path, content: str, *, encoding: str = "utf-8") -> PreparedAtomicText:
    """Prepare text for atomic publication without replacing the destination.

    The content is written to a temporary file in the destination directory,
    flushed, and has the destination mode and ownership applied and verified.
    The file is then fsynced. Call :meth:`PreparedAtomicText.commit` to publish
    atomically, or :meth:`PreparedAtomicText.discard` to clean up on failure.
    """
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)

    existing_mode, existing_uid, existing_gid = _destination_attributes(path)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(directory))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as handle:
            handle.write(content)
            handle.flush()
            _apply_attributes(tmp_path, mode=existing_mode, uid=existing_uid, gid=existing_gid)
            # fsync after metadata changes so both content and attributes are durable.
            os.fsync(handle.fileno())
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise

    return PreparedAtomicText(path=path, tmp_path=tmp_path)


def cleanup_stale_temp_files(
    path: Path, *, older_than: float = STALE_TEMP_AGE_SECONDS
) -> list[Path]:
    """Remove publication temp files left behind by an interrupted run.

    ``prepare_atomic_text`` writes ``.<name>.<random>.tmp`` next to the
    published file. A process killed between preparation and commit leaves the
    file behind, and nothing else removes it. Only files matching that exact
    pattern and older than ``older_than`` seconds are removed, so a concurrent
    publisher is not disturbed.

    Returns the paths that were removed.
    """
    cutoff = time.time() - older_than
    removed: list[Path] = []
    for candidate in path.parent.glob(f".{path.name}.*.tmp"):
        try:
            if not candidate.is_file() or candidate.stat().st_mtime > cutoff:
                continue
            candidate.unlink()
        except OSError:
            continue
        removed.append(candidate)
    return removed
