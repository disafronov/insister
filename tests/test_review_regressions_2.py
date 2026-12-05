"""Regression tests for the second independent review fixes."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from watchdog.events import FileClosedNoWriteEvent, FileOpenedEvent

from insister.cli import main
from insister.config import load_config
from insister.controller import Controller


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

    real_read = Path.read_text
    reads = {"count": 0}

    def flaky_read(self: Path, *args: object, **kwargs: object) -> str:
        if self == projection:
            reads["count"] += 1
            # Keep changing projection content so reconcile sees concurrent changes.
            return f'{{"a": {900 + reads["count"]}, "u": true}}'
        return real_read(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", flaky_read)

    controller = Controller(load_config(cfg))
    code = controller.run_once()

    assert code == 1
    state = controller._states["app"]
    assert state.last_success is False
    assert state.last_error is not None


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

    monkeypatch.setattr("insister.controller.atomic_write_text", boom)
    with pytest.raises(OSError, match="disk full"):
        controller.reconcile_document("app", reason="manual")

    ready_after_fail = bool(controller.ready)
    assert not ready_after_fail
    state = controller._states["app"]
    assert state.last_success is False

    # Recovery after failure.
    monkeypatch.setattr(
        "insister.controller.atomic_write_text",
        __import__("insister.fs", fromlist=["atomic_write_text"]).atomic_write_text,
    )
    controller.reconcile_document("app", reason="manual")
    assert controller.ready
    assert _load_json(projection)["a"] == 2


def test_stale_readiness_file_removed_before_invalid_config_oneshot(
    tmp_path: Path,
) -> None:
    readiness = tmp_path / "ready"
    readiness.write_text("ready\n", encoding="utf-8")
    bad_cfg = tmp_path / "missing.yaml"

    code = main(
        ["reconcile", "--config", str(bad_cfg), "--once", "--readiness-file", str(readiness)]
    )

    assert code == 2
    assert not readiness.exists()


def test_failed_oneshot_removes_stale_readiness_file(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    readiness = tmp_path / "ready"
    _write(base, '{"broken":')
    _write(projection, '{"a": 1}')
    _write(cfg, f"documents:\n  - name: app\n    base: {base}\n    projection: {projection}\n")
    readiness.write_text("ready\n", encoding="utf-8")

    code = main(["reconcile", "--config", str(cfg), "--once", "--readiness-file", str(readiness)])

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
