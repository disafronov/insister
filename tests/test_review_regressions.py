"""Regression tests for post-review fixes."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from insister.config import load_config
from insister.controller import Controller
from insister.merge import MergePolicy, reconcile


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _load_json(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_invalid_base_fails_oneshot_and_keeps_projection(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"broken":')
    _write(projection, '{"user": 1}')
    _write(cfg, f"documents:\n  - name: a\n    base: {base}\n    projection: {projection}\n")

    code = Controller(load_config(cfg)).run_once()
    assert code == 1
    assert _load_json(projection) == {"user": 1}


def test_invalid_projection_fails_oneshot_and_is_not_overwritten(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"managed": 1}')
    _write(projection, '{"broken":')
    _write(cfg, f"documents:\n  - name: a\n    base: {base}\n    projection: {projection}\n")

    code = Controller(load_config(cfg)).run_once()
    assert code == 1
    assert projection.read_text(encoding="utf-8") == '{"broken":'


def test_readiness_recovers_after_startup_failure(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"broken":')
    _write(projection, '{"managed": 1}')
    _write(
        cfg,
        f"""
documents:
  - name: a
    base: {base}
    projection: {projection}
watch:
  debounce_ms: 20
  reconcile_interval_seconds: 0.2
""",
    )

    controller = Controller(load_config(cfg))
    t = threading.Thread(target=controller.run, daemon=True)
    t.start()
    time.sleep(0.4)
    assert controller.ready is False

    # Atomic write avoids transient parse errors during test.
    tmp = base.with_suffix(".tmp")
    tmp.write_text('{"managed": 1, "x": 2}', encoding="utf-8")
    tmp.replace(base)
    deadline = time.time() + 5
    ready = False
    while time.time() < deadline:
        if controller.ready:
            ready = True  # type: ignore[unreachable]  # mypy cannot see threaded readiness change
            break
        time.sleep(0.05)
    if not ready:
        raise AssertionError("controller did not become ready")

    controller.stop()
    t.join(timeout=5)


def test_base_change_applied_when_projection_was_previously_written(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"a": 1}')
    _write(projection, '{"a": 999, "u": true}')
    _write(
        cfg,
        f"""
documents:
  - name: a
    base: {base}
    projection: {projection}
watch:
  debounce_ms: 20
  reconcile_interval_seconds: 60
""",
    )

    controller = Controller(load_config(cfg))
    t = threading.Thread(target=controller.run, daemon=True)
    t.start()
    time.sleep(0.5)
    assert _load_json(projection)["a"] == 1

    _write(base, '{"a": 2}')
    deadline = time.time() + 5
    ok = False
    while time.time() < deadline:
        if _load_json(projection).get("a") == 2:
            ok = True
            break
        time.sleep(0.05)

    controller.stop()
    t.join(timeout=5)
    assert ok


def test_scalar_union_override_rejected_when_projection_missing_key() -> None:
    with pytest.raises(ValueError, match=r"scalar|replace"):
        reconcile({"v": 1}, {}, MergePolicy(overrides={"/v": "union"}))


def test_scalar_union_override_rejected_on_type_conflict_copy() -> None:
    with pytest.raises(ValueError, match=r"scalar|replace"):
        reconcile({"a": {"v": 1}}, {"a": []}, MergePolicy(overrides={"/a/v": "union"}))
