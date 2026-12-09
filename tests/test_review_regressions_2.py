"""Regression tests for the second independent review fixes."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from watchdog.events import FileClosedNoWriteEvent, FileOpenedEvent

from insister.cli import main as cli_main
from insister.config import load_config
from insister.controller import Controller
from insister.document import DocumentError, load_document
from insister.fs import PreparedAtomicText
from insister.fs import prepare_atomic_text as _real_prepare_atomic_text


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _load_json(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_exhausted_concurrency_retries_fail_oneshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"a": 1}')
    _write(projection, '{"a": 999}')
    _write(cfg, f"documents:\n  - name: app\n    base: {base}\n    projection: {projection}\n")

    writes = {"n": 0}

    def prepare_and_change(
        path: Path, content: str, *, encoding: str = "utf-8"
    ) -> PreparedAtomicText:
        prepared = _real_prepare_atomic_text(path, content, encoding=encoding)
        writes["n"] += 1
        # Real external writer keeps changing projection before each pre-commit check.
        projection.write_text(
            f'{{"a": {900 + writes["n"]}, "u": true}}\n',
            encoding="utf-8",
        )
        return prepared

    monkeypatch.setattr("insister.controller.prepare_atomic_text", prepare_and_change)

    controller = Controller(load_config(cfg))
    code = controller.run_once()

    assert code == 1
    state = controller._states["app"]
    assert state.last_success is False
    assert state.last_error is not None
    # Last external write is preserved (no stale publish).
    assert json.loads(projection.read_text(encoding="utf-8")) == {"a": 902, "u": True}
    # Prepared temp files are cleaned up after discarded attempts.
    assert list(projection.parent.glob(f".{projection.name}.*.tmp")) == []


def test_filesystem_failure_after_success_marks_not_ready_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"a": 1}')
    _write(projection, '{"a": 1}')
    _write(cfg, f"documents:\n  - name: app\n    base: {base}\n    projection: {projection}\n")

    controller = Controller(load_config(cfg))
    assert controller.run_once() == 0
    assert controller.ready

    # Force a write path, then fail the atomic write.
    _write(base, '{"a": 2}')

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("insister.controller.prepare_atomic_text", boom)
    with pytest.raises(OSError, match="disk full"):
        controller.reconcile_document("app", reason="manual")

    ready_after_fail = bool(controller.ready)
    assert not ready_after_fail
    state = controller._states["app"]
    assert state.last_success is False

    # Recovery after failure.
    monkeypatch.setattr(
        "insister.controller.prepare_atomic_text",
        __import__("insister.fs", fromlist=["prepare_atomic_text"]).prepare_atomic_text,
    )
    controller.reconcile_document("app", reason="manual")
    assert controller.ready
    assert _load_json(projection)["a"] == 2


def test_invalid_config_preserves_existing_readiness_file(tmp_path: Path) -> None:
    """Without a valid configuration the readiness path cannot be proven safe.

    Removing it could delete a managed Base or Projection, so the stale marker
    is left in place; user data must never be destroyed to clean readiness.
    """
    readiness = tmp_path / "ready"
    readiness.write_text("ready\n", encoding="utf-8")
    bad_cfg = tmp_path / "missing.yaml"

    code = cli_main(
        ["reconcile", "--config", str(bad_cfg), "--once", "--readiness-file", str(readiness)]
    )

    assert code == 2
    assert readiness.read_text(encoding="utf-8") == "ready\n"


def test_failed_oneshot_removes_stale_readiness_file(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    readiness = tmp_path / "ready"
    _write(base, '{"broken":')
    _write(projection, '{"a": 1}')
    _write(cfg, f"documents:\n  - name: app\n    base: {base}\n    projection: {projection}\n")
    readiness.write_text("ready\n", encoding="utf-8")

    code = cli_main(
        ["reconcile", "--config", str(cfg), "--once", "--readiness-file", str(readiness)]
    )

    assert code == 1
    assert not readiness.exists()


def test_new_projection_file_uses_secure_default_mode(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"a": 1}')
    _write(cfg, f"documents:\n  - name: app\n    base: {base}\n    projection: {projection}\n")

    code = Controller(load_config(cfg)).run_once()

    assert code == 0
    mode = projection.stat().st_mode & 0o777
    assert mode == 0o600


def test_non_mutating_fs_events_do_not_schedule_reconcile(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"a": 1}')
    _write(projection, '{"a": 1}')
    _write(
        cfg,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
watch:
  debounce_ms: 20
  reconcile_interval_seconds: 60
""",
    )

    controller = Controller(load_config(cfg))
    calls: list[str] = []
    original = controller._schedule

    def tracked(name: str) -> None:
        calls.append(name)
        original(name)

    controller._schedule = tracked  # type: ignore[method-assign]
    try:
        controller._on_fs_event(FileOpenedEvent(str(projection)))
        controller._on_fs_event(FileClosedNoWriteEvent(str(projection)))
        time.sleep(0.2)
    finally:
        controller.stop()

    assert calls == []


def test_refresh_ready_does_not_restore_after_stop(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"a": 1}')
    _write(projection, '{"a": 1}')
    _write(cfg, f"documents:\n  - name: app\n    base: {base}\n    projection: {projection}\n")

    controller = Controller(load_config(cfg))
    assert controller.run_once() == 0
    assert controller.ready is True

    controller.stop()
    # Simulate in-flight reconcile completion trying to refresh readiness.
    controller._refresh_ready()
    assert not controller.ready


def test_stop_and_refresh_race_does_not_restore_readiness(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"a": 1}')
    _write(projection, '{"a": 1}')
    _write(cfg, f"documents:\n  - name: app\n    base: {base}\n    projection: {projection}\n")

    for _ in range(50):
        controller = Controller(load_config(cfg))
        assert controller.run_once() == 0
        barrier = threading.Barrier(2)

        def refresher(b: threading.Barrier = barrier, c: Controller = controller) -> None:
            b.wait()
            for _ in range(200):
                c._refresh_ready()

        def stopper(b: threading.Barrier = barrier, c: Controller = controller) -> None:
            b.wait()
            c.stop()

        t1 = threading.Thread(target=refresher)
        t2 = threading.Thread(target=stopper)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert controller.ready is False


def test_continuous_shutdown_removes_readiness_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    readiness = tmp_path / "ready"
    _write(base, '{"a": 1}')
    _write(projection, '{"a": 1}')
    _write(
        cfg,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
watch:
  debounce_ms: 20
  reconcile_interval_seconds: 60
""",
    )

    def run_then_stop(self: Controller) -> int:
        # Run reconciliation once, mark ready, then stop to simulate graceful shutdown.
        results = self.reconcile_all(reason="startup")
        self.stop()
        return 0 if all(v is None for v in results.values()) else 1

    monkeypatch.setattr(Controller, "run", run_then_stop)

    code = cli_main(["reconcile", "--config", str(cfg), "--readiness-file", str(readiness)])

    assert code == 0
    assert not readiness.exists()


def test_duplicate_json_key_does_not_leak_secret(tmp_path: Path) -> None:
    secret = "SECRET_KEY_123"
    bad = tmp_path / "bad.json"
    _write(bad, '{"' + secret + '": 1, "' + secret + '": 2}')

    with pytest.raises(DocumentError) as excinfo:
        load_document(bad)

    msg = str(excinfo.value)
    assert secret not in msg
    assert "Duplicate JSON object key" in msg


def test_duplicate_yaml_key_does_not_leak_secret(tmp_path: Path) -> None:
    secret = "SECRET_KEY_123"
    bad = tmp_path / "bad.yaml"
    _write(bad, f"{secret}: 1\n{secret}: 2\n")

    with pytest.raises(DocumentError) as excinfo:
        load_document(bad)

    msg = str(excinfo.value)
    assert secret not in msg
    assert "Duplicate YAML mapping key" in msg


def test_non_string_yaml_key_does_not_leak_secret(tmp_path: Path) -> None:
    # Non-string key (integer) should not be repr'd into message as content; type is safe.
    bad = tmp_path / "bad.yaml"
    _write(bad, "?\n  - 1\n  - 2\n: value\n")

    with pytest.raises(DocumentError) as excinfo:
        load_document(bad)

    msg = str(excinfo.value)
    assert "Unsupported non-string YAML mapping key" in msg


def test_signal_stop_flag_safe_when_ready_lock_held(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"a": 1}')
    _write(projection, '{"a": 1}')
    _write(cfg, f"documents:\n  - name: app\n    base: {base}\n    projection: {projection}\n")

    controller = Controller(load_config(cfg))
    assert controller.run_once() == 0

    # Simulate SIGTERM handler interrupting code that holds readiness lock.
    # Handler performs only a plain attribute write (no locks, no Event.set()).
    with controller._ready_lock:
        controller._stop_requested = True

    assert controller.stop_requested is True
    assert controller.ready is False
