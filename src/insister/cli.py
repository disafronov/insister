"""Command-line interface for Insister."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from insister import __version__
from insister.config import ConfigError, InsisterConfig, _path_identity, load_config
from insister.controller import Controller
from insister.document import DocumentError, load_document
from insister.merge import reconcile

LOG = logging.getLogger("insister")


_CONTEXT_FIELDS = (
    "document",
    "documents",
    "reason",
    "path",
    "error",
    "attempt",
    "event_type",
    "signal",
    "initialized",
    "errors",
    "conflicts",
    "changed_paths",
)


class _ContextFormatter(logging.Formatter):
    """Append selected structured ``extra`` fields to each log line.

    The controller logs contextual data via ``extra=``. The default formatter
    only prints ``message``, so without this the document name, path, and error
    context never reach the operator.
    """

    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        context = [
            f"{name}={getattr(record, name)}" for name in _CONTEXT_FIELDS if hasattr(record, name)
        ]
        return f"{message} {' '.join(context)}" if context else message


def _configure_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_ContextFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        handlers=[handler],
        force=True,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="insister", description="Declarative configuration reconciler."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Logging level (default: INFO).",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    reconcile = sub.add_parser("reconcile", help="Reconcile documents.")
    reconcile.add_argument(
        "--config", required=True, type=Path, help="Path to Insister config file."
    )
    reconcile.add_argument(
        "--once", action="store_true", help="Run one reconciliation pass and exit."
    )
    reconcile.add_argument(
        "--readiness-file",
        type=Path,
        default=None,
        help="Write this file when initial reconciliation has completed successfully.",
    )

    validate = sub.add_parser("validate", help="Validate configuration without reconciling.")
    validate.add_argument(
        "--config", required=True, type=Path, help="Path to Insister config file."
    )
    validate.add_argument(
        "--documents",
        action="store_true",
        help=(
            "Also load Base and Projection documents and validate the merge policy against "
            "Base. Off by default because documents may be provisioned after the config."
        ),
    )

    health = sub.add_parser("health", help="Check readiness file for container health checks.")
    health.add_argument("--readiness-file", required=True, type=Path, help="Readiness file path.")

    return parser


def _write_readiness_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ready\n", encoding="utf-8")


def _remove_readiness_file(path: Path | None) -> bool:
    """Remove a readiness file, returning whether it is absent afterwards.

    A missing file counts as success. Filesystem errors are reported and
    returned to the caller so readiness state is not treated as synchronized
    until removal actually succeeded.
    """
    if path is None:
        return True
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        LOG.error("readiness_file_remove_failed path=%s error=%s", path, exc)
        return False
    return True


def _same_file(left: Path, right: Path) -> bool:
    """Compare paths by identity, including symlinks, ``..`` and hard links."""
    try:
        return os.path.samefile(left, right)
    except OSError:
        # Missing paths cannot be compared by inode; fall back to resolved names.
        return _path_identity(left) == _path_identity(right)


def _readiness_conflicts(
    readiness_file: Path, config_path: Path, config: InsisterConfig | None
) -> list[str]:
    """Return configured paths that refer to the readiness file."""
    conflicts: list[str] = []
    if _same_file(readiness_file, config_path):
        conflicts.append(f"configuration file ({config_path})")
    if config is not None:
        for doc in config.documents:
            if _same_file(readiness_file, doc.base):
                conflicts.append(f"base of document {doc.name!r} ({doc.base})")
            if _same_file(readiness_file, doc.projection):
                conflicts.append(f"projection of document {doc.name!r} ({doc.projection})")
    return conflicts


def _report_readiness_conflict(readiness_file: Path, conflicts: list[str]) -> int:
    detail = "; ".join(conflicts)
    LOG.error(
        "readiness_file_conflict",
        extra={"path": str(readiness_file), "conflicts": conflicts},
    )
    print(
        f"Readiness file {readiness_file} conflicts with {detail}; "
        "refusing to modify the conflicting path.",
        file=sys.stderr,
    )
    return 2


def _remove_stale_readiness_file(readiness_file: Path | None) -> int | None:
    """Remove a stale readiness file, failing startup when removal is impossible."""
    if readiness_file is None:
        return None
    if _remove_readiness_file(readiness_file):
        return None
    LOG.error("readiness_file_stale_remove_failed path=%s", readiness_file)
    print(
        f"Cannot remove stale readiness file {readiness_file}; refusing to start.",
        file=sys.stderr,
    )
    return 1


def _remove_readiness_file_on_exit(path: Path | None, *, attempts: int = 3) -> bool:
    """Best-effort removal after the publisher thread has stopped.

    Once running, retries are handled by the readiness loop. At shutdown there
    is no loop left, so a couple of immediate retries are the only remaining
    chance to remove the marker. A persistent filesystem failure is reported and
    the marker may stay behind; no success is logged in that case.
    """
    for attempt in range(attempts):
        if _remove_readiness_file(path):
            return True
        if attempt + 1 < attempts:
            time.sleep(0.05)
    LOG.error("readiness_file_exit_cleanup_failed path=%s", path)
    return False


def _document_errors(config: InsisterConfig) -> list[tuple[str, str]]:
    """Return ``(document, error)`` pairs from loading and validating documents.

    Policy validation lives in :func:`insister.merge.reconcile` because
    ``merge_keys`` and overrides are checked against the actual Base document.
    Running it here catches typos that would otherwise only surface when the
    controller starts and readiness never becomes true.
    """
    errors: list[tuple[str, str]] = []
    for doc in config.documents:
        try:
            base = load_document(doc.base)
        except FileNotFoundError:
            errors.append((doc.name, f"Base document is missing: {doc.base}"))
            continue
        except (DocumentError, OSError) as exc:
            errors.append((doc.name, f"Base document is invalid: {doc.base}: {exc}"))
            continue

        projection: Any = base
        try:
            if doc.projection.exists():
                projection = load_document(doc.projection)
        except (DocumentError, OSError) as exc:
            errors.append((doc.name, f"Projection document is invalid: {doc.projection}: {exc}"))
            continue

        try:
            reconcile(base, projection, doc.policy)
        except (ValueError, TypeError) as exc:
            errors.append((doc.name, f"Policy is invalid for {doc.base}: {exc}"))
    return errors


def _cmd_validate(config_path: Path, *, documents: bool = False) -> int:
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        LOG.error("config_invalid", extra={"path": str(config_path), "error": str(exc)})
        print(f"Configuration is invalid: {exc}", file=sys.stderr)
        return 2
    if not documents:
        print(f"Configuration is valid: {len(config.documents)} document(s)")
        return 0

    errors = _document_errors(config)
    if errors:
        LOG.error("documents_invalid", extra={"errors": [name for name, _ in errors]})
        for name, message in errors:
            print(f"{name}: {message}", file=sys.stderr)
        return 1
    print(f"Configuration is valid: {len(config.documents)} document(s), documents checked")
    return 0


def _cmd_health(readiness_file: Path) -> int:
    # Readiness is signalled by the regular file created by the controller.
    # A directory (or another non-regular object) at that path is not a marker.
    if readiness_file.is_file():
        print("ready")
        return 0
    print("not ready", file=sys.stderr)
    return 1


def _prepare_readiness_file(
    readiness_file: Path | None, config_path: Path, config: InsisterConfig | None
) -> int | None:
    """Validate the readiness path and clear a stale file before startup.

    Returns a non-zero exit code when the run must not start, or ``None`` when
    it is safe to proceed. No destructive operation happens before the conflict
    checks, so an overlapping readiness path is never modified.
    """
    if readiness_file is None:
        return None
    conflicts = _readiness_conflicts(readiness_file, config_path, config)
    if conflicts:
        return _report_readiness_conflict(readiness_file, conflicts)
    if config is None:
        # Document paths are unknown until the configuration loads.
        return None
    # Never trust a stale readiness file from a previous run.
    return _remove_stale_readiness_file(readiness_file)


def _publish_readiness(controller: Controller, readiness_file: Path) -> None:
    """Keep the readiness file in sync with controller state until shutdown."""
    was_ready = False
    # A failed write may still have created the marker. Readiness is
    # existence-based, so a partially written file also counts as ready and
    # must be removed when the controller becomes not ready.
    marker_may_exist = False
    while not controller.stop_requested:
        is_ready = controller.ready
        if is_ready and not was_ready and not controller.stop_requested:
            marker_may_exist = True
            try:
                _write_readiness_file(readiness_file)
                LOG.info("readiness_file_written", extra={"path": str(readiness_file)})
                was_ready = True
            except OSError as exc:
                LOG.error("readiness_file_write_failed path=%s error=%s", readiness_file, exc)
                was_ready = False
        elif (
            not is_ready
            and (was_ready or marker_may_exist)
            and _remove_readiness_file(readiness_file)
        ):
            # Removal is retried until it succeeds: readiness is synchronized
            # only once the marker is actually gone.
            if was_ready:
                LOG.warning("readiness_file_removed", extra={"path": str(readiness_file)})
            was_ready = False
            marker_may_exist = False
        controller._stop_event.wait(timeout=0.2)
    # Final cleanup is performed by the main thread after join.


def _cmd_reconcile(config_path: Path, *, once: bool, readiness_file: Path | None) -> int:
    # Detect the config-file overlap before any destructive operation.
    failure = _prepare_readiness_file(readiness_file, config_path, None)
    if failure is not None:
        return failure

    try:
        config = load_config(config_path)
    except ConfigError as exc:
        LOG.error("config_invalid", extra={"path": str(config_path), "error": str(exc)})
        print(f"Configuration is invalid: {exc}", file=sys.stderr)
        # The configured Base/Projection paths are unknown without a valid
        # configuration, so the readiness path cannot be proven safe to remove.
        # Leave it untouched: a stale marker may survive, but user data is never
        # deleted to clean readiness.
        return 2

    # Check Base/Projection overlaps, then clear the stale readiness file.
    failure = _prepare_readiness_file(readiness_file, config_path, config)
    if failure is not None:
        return failure

    controller = Controller(config)

    if once:
        code = controller.run_once()
        if code == 0 and readiness_file is not None:
            try:
                _write_readiness_file(readiness_file)
            except OSError as exc:
                LOG.error("readiness_file_write_failed path=%s error=%s", readiness_file, exc)
                _remove_readiness_file(readiness_file)
                return 1
        else:
            _remove_readiness_file(readiness_file)
        return code

    def _handle_signal(signum: int, _frame: Any) -> None:
        LOG.info("signal_received", extra={"signal": signum})
        # Signal-handler safe: plain attribute write only (no locks, no Event.set()).
        controller._stop_requested = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    readiness_thread: threading.Thread | None = None
    if readiness_file is not None:
        readiness_thread = threading.Thread(
            target=_publish_readiness, args=(controller, readiness_file), daemon=True
        )
        readiness_thread.start()

    try:
        return controller.run()
    finally:
        controller.stop()
        if readiness_thread is not None:
            # Wait for readiness publisher to exit before final cleanup.
            readiness_thread.join()
        _remove_readiness_file_on_exit(readiness_file)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.log_level)

    if args.command == "validate":
        return _cmd_validate(args.config, documents=args.documents)
    if args.command == "health":
        return _cmd_health(args.readiness_file)
    if args.command == "reconcile":
        return _cmd_reconcile(args.config, once=args.once, readiness_file=args.readiness_file)

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
