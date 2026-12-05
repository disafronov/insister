"""Command-line interface for Insister."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from pathlib import Path
from typing import Any

from insister import __version__
from insister.config import ConfigError, load_config
from insister.controller import Controller

LOG = logging.getLogger("insister")


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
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

    health = sub.add_parser("health", help="Check readiness file for container health checks.")
    health.add_argument("--readiness-file", required=True, type=Path, help="Readiness file path.")

    return parser


def _write_readiness_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ready\n", encoding="utf-8")


def _remove_readiness_file(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        LOG.warning("readiness_file_remove_failed", extra={"path": str(path)})


def _cmd_validate(config_path: Path) -> int:
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        LOG.error("config_invalid", extra={"path": str(config_path), "error": str(exc)})
        print(f"Configuration is invalid: {exc}", file=sys.stderr)
        return 2
    print(f"Configuration is valid: {len(config.documents)} document(s)")
    return 0


def _cmd_health(readiness_file: Path) -> int:
    if readiness_file.exists():
        print("ready")
        return 0
    print("not ready", file=sys.stderr)
    return 1


def _cmd_reconcile(config_path: Path, *, once: bool, readiness_file: Path | None) -> int:
    # Never trust a stale readiness file from a previous run.
    _remove_readiness_file(readiness_file)

    try:
        config = load_config(config_path)
    except ConfigError as exc:
        LOG.error("config_invalid", extra={"path": str(config_path), "error": str(exc)})
        print(f"Configuration is invalid: {exc}", file=sys.stderr)
        return 2

    controller = Controller(config)

    if once:
        code = controller.run_once()
        if code == 0 and readiness_file is not None:
            try:
                _write_readiness_file(readiness_file)
            except OSError as exc:
                LOG.error(
                    "readiness_file_write_failed",
                    extra={"path": str(readiness_file), "error": str(exc)},
                )
                _remove_readiness_file(readiness_file)
                return 1
        else:
            _remove_readiness_file(readiness_file)
        return code

    def _handle_signal(signum: int, _frame: Any) -> None:
        LOG.info("signal_received", extra={"signal": signum})
        # Signal-handler safe: do not take locks that may be held by interrupted code.
        controller.request_stop()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    readiness_thread: threading.Thread | None = None
    if readiness_file is not None:

        def _sync_readiness() -> None:
            was_ready = False
            while not controller._stop_event.is_set():
                is_ready = controller.ready
                if is_ready and not was_ready and not controller._stop_event.is_set():
                    try:
                        _write_readiness_file(readiness_file)
                        LOG.info("readiness_file_written", extra={"path": str(readiness_file)})
                        was_ready = True
                    except OSError as exc:
                        LOG.error(
                            "readiness_file_write_failed",
                            extra={"path": str(readiness_file), "error": str(exc)},
                        )
                        was_ready = False
                elif not is_ready and was_ready:
                    _remove_readiness_file(readiness_file)
                    LOG.warning("readiness_file_removed", extra={"path": str(readiness_file)})
                    was_ready = False
                controller._stop_event.wait(timeout=0.2)
            # Final cleanup is performed by the main thread after join.

        readiness_thread = threading.Thread(target=_sync_readiness, daemon=True)
        readiness_thread.start()

    try:
        return controller.run()
    finally:
        controller.stop()
        if readiness_thread is not None:
            # Wait for readiness publisher to exit before final cleanup.
            readiness_thread.join()
        _remove_readiness_file(readiness_file)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.log_level)

    if args.command == "validate":
        return _cmd_validate(args.config)
    if args.command == "health":
        return _cmd_health(args.readiness_file)
    if args.command == "reconcile":
        return _cmd_reconcile(args.config, once=args.once, readiness_file=args.readiness_file)

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
