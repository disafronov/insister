"""Integration tests for the controller and filesystem reconciliation."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from insister.config import load_config
from insister.controller import Controller
from insister.fs import PreparedAtomicText
from insister.fs import prepare_atomic_text as _real_prepare_atomic_text


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _load_json(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_initial_reconcile_creates_missing_projection(tmp_path: Path) -> None:
    base = tmp_path / "base.yaml"
    projection = tmp_path / "projection.json"
    cfg_path = tmp_path / "insister.yaml"
    _write(base, "a: 1\nb:\n  x: true\n")
    _write(
        cfg_path,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
""",
    )

    config = load_config(cfg_path)
    controller = Controller(config)
    code = controller.run_once()

    assert code == 0
    assert projection.exists()
    assert _load_json(projection) == {"a": 1, "b": {"x": True}}


def test_reconcile_preserves_unmanaged_and_restores_managed(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg_path = tmp_path / "insister.yaml"
    _write(base, '{"managed": 1, "arr": [1]}')
    _write(projection, '{"managed": 999, "arr": [2], "user": "keep"}')
    _write(
        cfg_path,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
""",
    )

    code = Controller(load_config(cfg_path)).run_once()
    assert code == 0
    assert _load_json(projection) == {"managed": 1, "arr": [2, 1], "user": "keep"}


def test_invalid_base_does_not_overwrite_projection(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg_path = tmp_path / "insister.yaml"
    _write(base, '{"broken": ')
    _write(projection, '{"user": "keep"}')
    _write(
        cfg_path,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
""",
    )

    Controller(load_config(cfg_path)).run_once()
    assert _load_json(projection) == {"user": "keep"}


def test_comment_only_base_does_not_overwrite_projection(tmp_path: Path) -> None:
    """An empty (comment-only) Base must be an error, not a null document."""
    base = tmp_path / "base.yaml"
    projection = tmp_path / "projection.json"
    cfg_path = tmp_path / "insister.yaml"
    _write(base, "# declarative values will be added later\n")
    _write(projection, '{"user": "keep"}')
    _write(
        cfg_path,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
""",
    )

    code = Controller(load_config(cfg_path)).run_once()
    assert code == 1
    assert _load_json(projection) == {"user": "keep"}


def test_no_write_when_semantically_identical(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg_path = tmp_path / "insister.yaml"
    _write(base, '{"a": 1}')
    _write(projection, '{\n  "a": 1\n}\n')
    before = projection.stat().st_mtime_ns
    _write(
        cfg_path,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
""",
    )

    time.sleep(0.01)
    Controller(load_config(cfg_path)).run_once()
    after = projection.stat().st_mtime_ns
    assert after == before


def test_controller_run_observes_changes_and_stops(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg_path = tmp_path / "insister.yaml"
    _write(base, '{"managed": 1}')
    _write(projection, '{"managed": 1, "user": true}')
    _write(
        cfg_path,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
watch:
  debounce_ms: 50
  reconcile_interval_seconds: 1
""",
    )

    controller = Controller(load_config(cfg_path))

    thread = threading.Thread(target=controller.run, daemon=True)
    thread.start()

    # Wait for readiness/initial pass.
    deadline = time.time() + 5
    while time.time() < deadline:
        if projection.exists():
            data = _load_json(projection)
            if data.get("managed") == 1:
                break
        time.sleep(0.05)

    # Simulate app changing managed value.
    _write(projection, '{"managed": 999, "user": true}')
    deadline = time.time() + 5
    corrected = False
    while time.time() < deadline:
        data = _load_json(projection)
        if data.get("managed") == 1 and data.get("user") is True:
            corrected = True
            break
        time.sleep(0.05)

    controller.stop()
    thread.join(timeout=5)

    assert corrected, f"Projection was not corrected in time: {_load_json(projection)}"


def test_concurrent_projection_write_during_prepare_is_not_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An external writer updating Projection during temp-file preparation must not be overwritten.

    Regression for https://github.com/disafronov/insister/issues/4
    """
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg_path = tmp_path / "insister.yaml"
    _write(base, '{"managed": 1}')
    _write(projection, '{"managed": 999}')
    _write(
        cfg_path,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
""",
    )

    injected = {"done": False}

    def prepare_and_inject(
        path: Path, content: str, *, encoding: str = "utf-8"
    ) -> PreparedAtomicText:
        prepared = _real_prepare_atomic_text(path, content, encoding=encoding)
        if not injected["done"]:
            injected["done"] = True
            # Simulate an external writer updating Projection after temp-file
            # preparation but before the controller's final pre-commit check.
            projection.write_text('{"managed": 999, "external": "keep"}\n', encoding="utf-8")
        return prepared

    monkeypatch.setattr("insister.controller.prepare_atomic_text", prepare_and_inject)

    controller = Controller(load_config(cfg_path))
    code = controller.run_once()

    assert code == 0
    assert _load_json(projection) == {"managed": 1, "external": "keep"}


def test_concurrent_projection_write_retries_and_preserves_unmanaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent projection changes trigger a bounded retry and preserve unmanaged data."""
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg_path = tmp_path / "insister.yaml"
    _write(base, '{"managed": 1, "arr": [1]}')
    _write(projection, '{"managed": 999, "arr": [2]}')
    _write(
        cfg_path,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
""",
    )

    injected = {"done": False}

    def prepare_and_inject(
        path: Path, content: str, *, encoding: str = "utf-8"
    ) -> PreparedAtomicText:
        prepared = _real_prepare_atomic_text(path, content, encoding=encoding)
        if not injected["done"]:
            injected["done"] = True
            # Real external writer update after prepare and before pre-commit check.
            projection.write_text(
                '{"managed": 999, "arr": [2], "user": "added"}\n',
                encoding="utf-8",
            )
        return prepared

    monkeypatch.setattr("insister.controller.prepare_atomic_text", prepare_and_inject)

    controller = Controller(load_config(cfg_path))
    code = controller.run_once()

    assert code == 0
    assert _load_json(projection) == {"managed": 1, "arr": [2, 1], "user": "added"}


def test_residual_race_between_final_check_and_replace_can_lose_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Known limitation: a write in the final-check->replace window can be overwritten.

    This deterministic test documents the residual race. It is not a fix: without
    cooperative writers there is no portable compare-and-swap rename primitive.
    """
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg_path = tmp_path / "insister.yaml"
    _write(base, '{"managed": 1}')
    _write(projection, '{"managed": 999}')
    _write(
        cfg_path,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
""",
    )

    real_commit = PreparedAtomicText.commit
    injected = {"done": False}

    def commit_with_race(self: PreparedAtomicText) -> None:
        if not injected["done"] and self.path == projection:
            injected["done"] = True
            # External writer lands in the remaining final-check->replace window.
            projection.write_text('{"managed": 999, "external": "lost"}\n', encoding="utf-8")
        real_commit(self)

    monkeypatch.setattr(PreparedAtomicText, "commit", commit_with_race)

    controller = Controller(load_config(cfg_path))
    code = controller.run_once()

    assert code == 0
    # Residual limitation: the external unmanaged field is overwritten.
    assert _load_json(projection) == {"managed": 1}

    # A later reconciliation cannot restore unmanaged data that was already lost.
    controller.reconcile_document("app", reason="manual")
    assert _load_json(projection) == {"managed": 1}


def test_dotdot_after_symlinked_directory_uses_posix_resolution(tmp_path: Path) -> None:
    """``link/..`` must resolve through the symlink, not lexically."""
    mount = tmp_path / "mount"
    mount.mkdir()
    other = tmp_path / "other"
    (other / "dir").mkdir(parents=True)
    _write(other / "base.json", '{"managed": 7}')
    (mount / "link").symlink_to(other / "dir")
    # Decoy at the lexically normalized location.
    _write(mount / "base.json", '{"managed": 99}')

    projection = tmp_path / "app.json"
    cfg_path = tmp_path / "insister.yaml"
    _write(
        cfg_path,
        f"""
documents:
  - name: app
    base: {mount}/link/../base.json
    projection: {projection}
""",
    )

    config = load_config(cfg_path)
    assert config.documents[0].base == mount / "link" / ".." / "base.json"

    assert Controller(config).run_once() == 0
    assert _load_json(projection) == {"managed": 7}
