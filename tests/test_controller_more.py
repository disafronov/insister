"""Additional integration tests for controller behavior."""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

import pytest

from insister.config import load_config
from insister.controller import Controller


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _load_json(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_multiple_documents_are_independent(tmp_path: Path) -> None:
    base_a = tmp_path / "a.base.json"
    proj_a = tmp_path / "a.proj.json"
    base_b = tmp_path / "b.base.json"
    proj_b = tmp_path / "b.proj.json"
    cfg = tmp_path / "insister.yaml"
    _write(base_a, '{"a": 1}')
    _write(proj_a, '{"a": 9, "ua": true}')
    _write(base_b, '{"b": 2}')
    _write(proj_b, '{"b": 9, "ub": true}')
    _write(
        cfg,
        f"""
documents:
  - name: a
    base: {base_a}
    projection: {proj_a}
  - name: b
    base: {base_b}
    projection: {proj_b}
""",
    )

    code = Controller(load_config(cfg)).run_once()
    assert code == 0
    assert _load_json(proj_a) == {"a": 1, "ua": True}
    assert _load_json(proj_b) == {"b": 2, "ub": True}


def test_missing_base_is_error_and_projection_not_overwritten(tmp_path: Path) -> None:
    base = tmp_path / "missing.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(projection, '{"user": 1}')
    _write(
        cfg,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
""",
    )

    code = Controller(load_config(cfg)).run_once()
    assert code == 1
    assert _load_json(projection) == {"user": 1}


def test_periodic_reconcile_recovers_missed_event(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"managed": 1}')
    _write(projection, '{"managed": 1}')
    _write(
        cfg,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
watch:
  debounce_ms: 10
  reconcile_interval_seconds: 0.2
""",
    )

    controller = Controller(load_config(cfg))

    t = threading.Thread(target=controller.run, daemon=True)
    t.start()
    time.sleep(0.5)

    # Change projection without relying on watcher timing (periodic should fix).
    _write(projection, '{"managed": 999, "user": "x"}')
    deadline = time.time() + 5
    ok = False
    while time.time() < deadline:
        data = _load_json(projection)
        if data.get("managed") == 1 and data.get("user") == "x":
            ok = True
            break
        time.sleep(0.1)

    controller.stop()
    t.join(timeout=5)
    assert ok


def test_debounce_timer_marker_is_removed_after_run(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"managed": 1}')
    _write(projection, '{"managed": 1}')
    _write(
        cfg,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
watch:
  debounce_ms: 10
  reconcile_interval_seconds: 60
""",
    )

    controller = Controller(load_config(cfg))
    controller._schedule("app")
    timer = controller._pending["app"]
    timer.join(timeout=5)

    assert not timer.is_alive()
    assert controller._pending == {}


def test_atomic_replacement_of_base_is_observed(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"managed": 1}')
    _write(projection, '{"managed": 1}')
    _write(
        cfg,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
watch:
  debounce_ms: 20
  reconcile_interval_seconds: 1
""",
    )

    controller = Controller(load_config(cfg))

    t = threading.Thread(target=controller.run, daemon=True)
    t.start()
    time.sleep(0.5)

    # Atomically replace base.
    tmp = base.with_suffix(".tmp")
    tmp.write_text('{"managed": 2}', encoding="utf-8")
    tmp.replace(base)

    deadline = time.time() + 5
    ok = False
    while time.time() < deadline:
        if _load_json(projection).get("managed") == 2:
            ok = True
            break
        time.sleep(0.1)

    controller.stop()
    t.join(timeout=5)
    assert ok


def test_dry_run_reports_change_without_writing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="insister")
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"managed": 2}')
    _write(projection, '{"managed": 1, "user": "keep"}')
    _write(
        cfg,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
""",
    )
    before = projection.read_text(encoding="utf-8")

    controller = Controller(load_config(cfg), dry_run=True)
    assert controller.run_once() == 0

    assert projection.read_text(encoding="utf-8") == before
    records = [r for r in caplog.records if r.getMessage() == "projection_would_change"]
    assert records
    # `extra=` fields are attached dynamically; LogRecord does not declare them.
    assert records[0].changed_paths == ["/managed"]  # type: ignore[attr-defined]


def test_dry_run_initializes_nothing(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"managed": 2}')
    _write(
        cfg,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
""",
    )

    controller = Controller(load_config(cfg), dry_run=True)
    assert controller.run_once() == 0

    assert not projection.exists()
