"""Long-running reconciliation controller."""

from __future__ import annotations

import copy
import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from watchdog.events import FileSystemEvent, FileSystemEventHandler, FileSystemMovedEvent
from watchdog.observers import Observer

from insister.config import DocumentConfig, InsisterConfig
from insister.document import (
    DocumentError,
    detect_format,
    dumps_document,
    load_document,
    parse_document_text,
    semantically_equal,
)
from insister.fs import prepare_atomic_text
from insister.merge import _json_equal as json_equal
from insister.merge import reconcile

logger = logging.getLogger("insister")


class ReconcileError(RuntimeError):
    """Raised when a document cannot be reconciled."""


@dataclass
class DocumentState:
    """Mutable runtime state for one managed document."""

    config: DocumentConfig
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_error: str | None = None
    last_success: bool = False


def _read_text_if_exists(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _load_document_for_reconcile(path: Path, *, kind: str) -> Any:
    try:
        return load_document(path)
    except (FileNotFoundError, DocumentError):
        raise
    except OSError as exc:
        raise DocumentError(f"Cannot read {kind} document {path}: {exc}") from exc


def _collect_diff_paths(before: Any, after: Any, prefix: str = "") -> list[str]:
    """Collect a small set of changed JSON Pointer paths for logging.

    This is intentionally shallow/compact: it reports paths where the reconciled
    projection differs from the observed projection.
    """
    if json_equal(before, after):
        return []
    # If values differ and are not both dicts, report this path.
    if not isinstance(before, dict) or not isinstance(after, dict):
        return [prefix or ""]
    keys = sorted(set(before) | set(after))
    out: list[str] = []
    for key in keys:
        child = f"{prefix}/{key.replace('~', '~0').replace('/', '~1')}"
        if key not in after:
            out.append(child)
            continue
        if key not in before:
            out.append(child)
            continue
        out.extend(_collect_diff_paths(before[key], after[key], child))
        if len(out) >= 20:
            return out[:20]
    return out[:20]


class Controller:
    """Reconciles configured documents on startup, on changes, and periodically."""

    def __init__(self, config: InsisterConfig) -> None:
        self.config = config
        self._states = {doc.name: DocumentState(config=doc) for doc in config.documents}
        self._observer = Observer()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._ready = threading.Event()
        self._ready_lock = threading.Lock()
        # Plain flag for signal handlers (threading.Event.set() is not signal-safe).
        self._stop_requested: bool = False
        self._pending: dict[str, threading.Timer] = {}
        self._pending_lock = threading.Lock()
        # Scheduled reconciliations currently executing. Kept under the same
        # lock as _pending so shutdown can take a consistent snapshot.
        self._active_reconciles: set[threading.Thread] = set()
        # Documents with a scheduled reconciliation in flight and the monotonic
        # time of the last event observed while it ran. Together they collapse a
        # sustained event stream into one running pass plus one follow-up pass.
        self._running: set[str] = set()
        self._dirty: dict[str, float] = {}
        self._debounce_seconds = max(config.watch.debounce_ms, 0) / 1000.0

    @property
    def stop_requested(self) -> bool:
        # bool() prevents mypy from narrowing to Literal[False] across the loop.
        return bool(self._stop_requested) or self._stop_event.is_set()

    @property
    def ready(self) -> bool:
        # Readiness is never reported after shutdown has started.
        return self._ready.is_set() and not self.stop_requested

    def _refresh_ready(self) -> None:
        # Never publish readiness after shutdown has started.
        with self._ready_lock:
            if self.stop_requested:
                self._ready.clear()
                return
            if self._states and all(
                s.last_success and s.last_error is None for s in self._states.values()
            ):
                self._ready.set()
            else:
                self._ready.clear()

    def request_stop(self) -> None:
        """Request shutdown from normal context."""
        self._stop_requested = True
        self._stop_event.set()
        self._wake_event.set()

    def stop(self) -> None:
        self.request_stop()
        with self._ready_lock:
            self._ready.clear()
        with self._pending_lock:
            timers = list(self._pending.values())
            self._pending.clear()
            self._dirty.clear()
            active = list(self._active_reconciles)
        for timer in timers:
            timer.cancel()
        current = threading.current_thread()
        waiting: set[threading.Thread] = {timer for timer in timers if timer is not current}
        waiting.update(thread for thread in active if thread is not current)
        # Joining outside the lock lets callbacks finish their bookkeeping.
        for thread in waiting:
            thread.join()

    def _arm_timer_locked(self, name: str, delay: float) -> None:
        """Replace the pending timer for ``name`` with one firing after ``delay``.

        The caller must hold ``_pending_lock``.
        """
        existing = self._pending.get(name)
        if existing is not None:
            existing.cancel()
        timer = threading.Timer(delay, self._run_scheduled, args=(name,))
        timer.daemon = True
        self._pending[name] = timer
        timer.start()

    def _schedule(self, name: str) -> None:
        with self._pending_lock:
            # Re-check under the lock: stop() may have started between the event
            # and timer registration.
            if self.stop_requested:
                return
            if name in self._running:
                # A scheduled pass for this document is already executing.
                # Remember the latest event instead of stacking another thread
                # that would only block on the document lock. Exactly one
                # follow-up pass runs when the current one finishes.
                self._dirty[name] = time.monotonic()
                return
            self._arm_timer_locked(name, self._debounce_seconds)

    def _run_scheduled(self, name: str) -> None:
        current = threading.current_thread()
        with self._pending_lock:
            # A newer timer may have replaced this one, or shutdown may have
            # started while this timer was waking up.
            if self._pending.get(name) is not current:
                return
            self._pending.pop(name, None)
            if self.stop_requested:
                return
            self._running.add(name)
            self._active_reconciles.add(current)
        try:
            self.reconcile_document(name, reason="watch")
        except Exception:
            logger.exception("reconciliation_failed", extra={"document": name, "reason": "watch"})
        finally:
            with self._pending_lock:
                self._active_reconciles.discard(current)
                self._running.discard(name)
                dirty_at = self._dirty.pop(name, None)
                if dirty_at is not None and not self.stop_requested:
                    # Events arrived while this pass ran. Arm exactly one
                    # follow-up after the remaining debounce window of the last
                    # event, so the debounce guarantee is preserved without
                    # piling up one thread per event.
                    remaining = max(0.0, dirty_at + self._debounce_seconds - time.monotonic())
                    self._arm_timer_locked(name, remaining)

    def _document_names_for_path(self, changed: Path) -> frozenset[str]:
        """Return documents whose configured paths currently resolve to a path.

        Symlinks can be re-pointed while the controller runs. Any precomputed
        resolution would be stale and could both miss documents that now share
        a target and report documents that no longer do, so resolution is done
        per event.
        """
        try:
            resolved = changed.resolve()
        except OSError:
            return frozenset()
        matched: set[str] = set()
        for doc in self.config.documents:
            for path in (doc.base, doc.projection):
                try:
                    if path.resolve() == resolved:
                        matched.add(doc.name)
                        break
                except OSError:
                    continue
        return frozenset(matched)

    def _on_fs_event(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        # Ignore non-mutating events (e.g. read/open/close-no-write) to avoid loops.
        if event.event_type in {"opened", "closed_no_write"}:
            return
        src = event.src_path
        paths = [Path(src if isinstance(src, str) else src.decode())]
        if isinstance(event, FileSystemMovedEvent):
            dest = event.dest_path
            if dest:
                paths.append(Path(dest if isinstance(dest, str) else dest.decode()))

        affected: set[str] = set()
        for p in paths:
            affected.update(self._document_names_for_path(p))

        for name in affected:
            logger.debug("fs_event", extra={"document": name, "event_type": event.event_type})
            self._schedule(name)

    def _start_watch(self) -> None:
        dirs: set[Path] = set()
        for doc in self.config.documents:
            dirs.add(doc.base.parent)
            dirs.add(doc.projection.parent)

        handler = _WatchHandler(self)
        for directory in sorted(dirs):
            directory.mkdir(parents=True, exist_ok=True)
            self._observer.schedule(handler, str(directory), recursive=False)
        self._observer.start()

    def reconcile_document(self, name: str, *, reason: str) -> None:
        state = self._states[name]
        with state.lock:
            try:
                self._reconcile_locked(state, reason=reason)
            except Exception as exc:
                state.last_error = str(exc)
                state.last_success = False
                self._refresh_ready()
                raise
            else:
                state.last_error = None
                state.last_success = True
                self._refresh_ready()

    def _reconcile_locked(self, state: DocumentState, *, reason: str) -> None:  # noqa: PLR0912, PLR0915
        doc = state.config
        # Load base.
        try:
            base = _load_document_for_reconcile(doc.base, kind="base")
        except FileNotFoundError as exc:
            logger.error(
                "base_missing",
                extra={"document": doc.name, "reason": reason, "path": str(doc.base)},
            )
            raise ReconcileError(f"Base document is missing: {doc.base}") from exc
        except DocumentError as exc:
            logger.error(
                "base_invalid",
                extra={
                    "document": doc.name,
                    "reason": reason,
                    "path": str(doc.base),
                    "error": str(exc),
                },
            )
            # Do not overwrite a valid Projection using invalid Base.
            raise ReconcileError(f"Base document is invalid: {doc.base}: {exc}") from exc

        # Load projection.
        projection_missing = False
        projection_text_before: str | None = None
        try:
            projection_text_before = _read_text_if_exists(doc.projection)
            if projection_text_before is None:
                projection_missing = True
                projection = copy.deepcopy(base)
            else:
                projection = parse_projection_text(projection_text_before, doc.projection)
        except DocumentError as exc:
            logger.warning(
                "projection_invalid",
                extra={
                    "document": doc.name,
                    "reason": reason,
                    "path": str(doc.projection),
                    "error": str(exc),
                },
            )
            # Do not silently discard unmanaged configuration.
            # Allow transient incomplete writes to settle.
            raise ReconcileError(
                f"Projection document is invalid: {doc.projection}: {exc}"
            ) from exc

        # Reconcile.
        try:
            reconciled = reconcile(base, projection, doc.policy)
        except Exception as exc:
            logger.error(
                "reconcile_failed",
                extra={"document": doc.name, "reason": reason, "error": str(exc)},
            )
            raise

        # Avoid unnecessary writes when semantically identical.
        # Missing projection must still be initialized from Base.
        if projection_missing:
            pass
        elif semantically_equal(projection, reconciled):
            logger.debug("projection_unchanged", extra={"document": doc.name, "reason": reason})
            return

        fmt = detect_format(doc.projection)
        new_text = dumps_document(reconciled, fmt=fmt)

        # If text is byte-identical, do not write.
        if projection_text_before == new_text:
            logger.debug(
                "projection_text_unchanged", extra={"document": doc.name, "reason": reason}
            )
            return

        # Optimistic concurrency: prepare the temp file, then perform the final
        # check immediately before atomic replacement. This minimizes the race
        # window to the OS rename itself; without cooperation from external
        # writers there is no portable atomic compare-and-swap rename primitive.
        max_attempts = 2
        for attempt in range(max_attempts):
            prepared = prepare_atomic_text(doc.projection, new_text)
            try:
                current_text = _read_text_if_exists(doc.projection)
                if current_text != projection_text_before:
                    prepared.discard()
                    logger.info(
                        "projection_changed_during_reconcile",
                        extra={"document": doc.name, "reason": reason, "attempt": attempt + 1},
                    )
                    if attempt + 1 >= max_attempts:
                        logger.warning(
                            "projection_retry_abandoned",
                            extra={"document": doc.name, "reason": reason},
                        )
                        raise ReconcileError(
                            "Projection changed concurrently during reconciliation: "
                            f"{doc.projection}"
                        )
                    projection_missing = current_text is None
                    if projection_missing:
                        projection = copy.deepcopy(base)
                    else:
                        try:
                            assert current_text is not None
                            projection = parse_projection_text(current_text, doc.projection)
                        except DocumentError as exc:
                            logger.warning(
                                "projection_invalid_retry",
                                extra={
                                    "document": doc.name,
                                    "reason": reason,
                                    "error": str(exc),
                                },
                            )
                            raise ReconcileError(
                                "Projection document is invalid during retry: "
                                f"{doc.projection}: {exc}"
                            ) from exc
                    reconciled = reconcile(base, projection, doc.policy)
                    new_text = dumps_document(reconciled, fmt=fmt)
                    if not projection_missing and semantically_equal(projection, reconciled):
                        logger.debug(
                            "projection_unchanged_after_retry",
                            extra={"document": doc.name, "reason": reason},
                        )
                        return
                    projection_text_before = current_text
                    continue

                prepared.commit()
                changed_paths = _collect_diff_paths(projection, reconciled)
            except Exception:
                prepared.discard()
                raise

            logger.info(
                "projection_reconciled",
                extra={
                    "document": doc.name,
                    "reason": reason,
                    "path": str(doc.projection),
                    "changed_paths": changed_paths,
                    "initialized": projection_missing,
                },
            )
            return

        # Defensive: the loop always returns or raises.
        raise ReconcileError(  # pragma: no cover
            f"Projection changed concurrently during reconciliation: {doc.projection}"
        )

    def reconcile_all(self, *, reason: str) -> dict[str, Exception | None]:
        results: dict[str, Exception | None] = {}
        for doc in self.config.documents:
            try:
                self.reconcile_document(doc.name, reason=reason)
                results[doc.name] = None
            except Exception as exc:
                results[doc.name] = exc
                logger.warning(
                    "document_reconcile_error",
                    extra={"document": doc.name, "reason": reason, "error": str(exc)},
                )
        self._refresh_ready()
        return results

    def run(self) -> int:
        """Run until stopped. Returns process exit code."""
        logger.info(
            "controller_starting", extra={"documents": [d.name for d in self.config.documents]}
        )
        self._ready.clear()
        self._start_watch()
        try:
            results = self.reconcile_all(reason="startup")
            errors = {name: exc for name, exc in results.items() if isinstance(exc, Exception)}
            if errors:
                logger.warning(
                    "initial_reconciliation_completed_with_errors",
                    extra={"errors": list(errors)},
                )
            else:
                logger.info("initial_reconciliation_completed")

            interval = self.config.watch.reconcile_interval_seconds
            next_periodic = time.monotonic() + interval
            while not self._stop_event.is_set():
                if self._stop_requested:
                    break
                wait_for = min(1.0, max(0.0, next_periodic - time.monotonic()))
                self._wake_event.wait(timeout=wait_for)
                self._wake_event.clear()
                if self._stop_requested or self._stop_event.is_set():
                    break
                now = time.monotonic()
                if now < next_periodic:
                    continue
                self.reconcile_all(reason="periodic")
                next_periodic = time.monotonic() + interval
            return 0
        finally:
            self.stop()
            try:
                self._observer.stop()
                self._observer.join(timeout=5)
            except Exception:
                logger.exception("observer_stop_failed")
            logger.info("controller_stopped")

    def run_once(self) -> int:
        """Run one reconciliation pass and exit."""
        logger.info(
            "oneshot_starting", extra={"documents": [d.name for d in self.config.documents]}
        )
        results = self.reconcile_all(reason="once")
        errors = {name: exc for name, exc in results.items() if exc is not None}
        if errors:
            logger.error("oneshot_completed_with_errors", extra={"errors": list(errors)})
            return 1
        logger.info("oneshot_completed")
        return 0


class _WatchHandler(FileSystemEventHandler):
    """watchdog handler delegating to the controller."""

    def __init__(self, controller: Controller) -> None:
        super().__init__()
        self._controller = controller

    def dispatch(self, event: FileSystemEvent) -> None:
        try:
            self._controller._on_fs_event(event)
        except Exception:
            logger.exception("watch_dispatch_error")


def parse_projection_text(text: str, path: Path) -> Any:
    fmt = detect_format(path)
    if text == "":
        raise DocumentError(f"Document is empty: {path}")
    return parse_document_text(text, fmt=fmt, source=str(path))
