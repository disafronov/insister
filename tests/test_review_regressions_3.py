"""Regression tests for the follow-up review after PR #6 (watcher paths)."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

from insister.config import InsisterConfig, load_config
from insister.controller import Controller


class _TrackingController(Controller):
    """Controller that records reconciliation reasons for watcher assertions."""

    def __init__(self, config: InsisterConfig) -> None:
        super().__init__(config)
        self.reasons: list[str] = []
        self.calls: list[tuple[str, str]] = []

    def reconcile_document(self, name: str, *, reason: str) -> None:
        self.reasons.append(reason)
        self.calls.append((name, reason))
        super().reconcile_document(name, reason=reason)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _load_json(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


def _build_configmap_mount(root: Path, version: str, content: str) -> Path:
    """Create an atomic-writer style ConfigMap layout.

    Mirrors kubelet: data lives in a hidden timestamped directory, ``..data``
    points to it, and the user-visible file is a stable symlink through
    ``..data`` (not recreated on update while it still exists).
    """
    (root / f"..{version}").mkdir(parents=True, exist_ok=True)
    (root / f"..{version}" / "base.json").write_text(content, encoding="utf-8")
    tmp_link = root / "..data_tmp"
    tmp_link.symlink_to(f"..{version}")
    os.replace(tmp_link, root / "..data")
    visible = root / "base.json"
    if not visible.is_symlink():
        visible.symlink_to("..data/base.json")
    return visible


def _retarget(link: Path, target: str) -> None:
    """Atomically re-point a symlink."""
    tmp_link = link.with_name(f"{link.name}.tmp")
    tmp_link.symlink_to(target)
    os.replace(tmp_link, link)


def _run_controller(controller: Controller) -> threading.Thread:
    thread = threading.Thread(target=controller.run, daemon=True)
    thread.start()
    return thread


def _stop_controller(controller: Controller, thread: threading.Thread) -> None:
    controller.stop()
    thread.join(timeout=5)
    assert not thread.is_alive()


def _wait_idle(controller: Controller, timeout: float = 2.0) -> None:
    """Wait until debounce timers have drained."""
    assert _wait_for(lambda: not controller._pending, timeout=timeout)
    time.sleep(0.1)


def test_watcher_tracks_dynamic_symlink_target(tmp_path: Path) -> None:
    """Watcher must follow a Base symlink after its target changes at runtime."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    target_v1 = config_dir / "target-v1.json"
    target_v2 = config_dir / "target-v2.json"
    base = config_dir / "base.json"
    _write(target_v1, '{"managed": 1}')
    base.symlink_to("target-v1.json")
    projection = tmp_path / "app.json"
    cfg = tmp_path / "insister.yaml"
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
  reconcile_interval_seconds: 60
""",
    )

    controller = Controller(load_config(cfg))
    thread = _run_controller(controller)
    try:
        assert _wait_for(lambda: _load_json(projection).get("managed") == 1)

        # The index resolves the Base symlink at startup. Writing through the
        # initial target must still trigger a watch-driven reconciliation.
        _write(target_v1, '{"managed": 2}')
        assert _wait_for(lambda: _load_json(projection).get("managed") == 2)

        # Atomically re-point the Base symlink and let that event settle.
        _write(target_v2, '{"managed": 3}')
        tmp_link = config_dir / "base.json.tmp"
        tmp_link.symlink_to("target-v2.json")
        os.replace(tmp_link, base)
        time.sleep(0.3)
        assert _load_json(projection).get("managed") == 3

        # Writing through the *new* target must trigger reconciliation too.
        _write(target_v2, '{"managed": 4}')
        assert _wait_for(lambda: _load_json(projection).get("managed") == 4)
    finally:
        _stop_controller(controller, thread)


def test_watcher_reconciles_when_configmap_mount_appears(tmp_path: Path) -> None:
    """Watcher must follow Kubernetes symlinks created after startup."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    base = config_dir / "base.json"
    projection = tmp_path / "app.json"
    cfg = tmp_path / "insister.yaml"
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

    controller = _TrackingController(load_config(cfg))

    thread = _run_controller(controller)
    try:
        time.sleep(0.3)
        assert "watch" not in controller.reasons

        _build_configmap_mount(config_dir, "2026_01_01_00_00_00.000000001", '{"managed": 1}')

        assert _wait_for(lambda: projection.exists() and _load_json(projection)["managed"] == 1)
        assert "watch" in controller.reasons
    finally:
        _stop_controller(controller, thread)


def test_periodic_reconcile_applies_configmap_data_swap(tmp_path: Path) -> None:
    """An atomic ``..data`` swap must be applied by periodic reconciliation."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    base = _build_configmap_mount(config_dir, "2026_01_01_00_00_00.000000001", '{"managed": 1}')
    assert os.readlink(base) == "..data/base.json"
    projection = tmp_path / "app.json"
    cfg = tmp_path / "insister.yaml"
    _write(
        cfg,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
watch:
  debounce_ms: 20
  reconcile_interval_seconds: 0.2
""",
    )

    controller = Controller(load_config(cfg))
    thread = _run_controller(controller)
    try:
        assert _wait_for(lambda: projection.exists() and _load_json(projection)["managed"] == 1)

        _build_configmap_mount(config_dir, "2026_01_01_00_00_01.000000001", '{"managed": 2}')
        # Kubelet keeps the existing user-visible symlink on update.
        assert os.readlink(base) == "..data/base.json"

        assert _wait_for(lambda: _load_json(projection).get("managed") == 2)
    finally:
        _stop_controller(controller, thread)


def test_watcher_reconciles_all_documents_with_shared_new_target(tmp_path: Path) -> None:
    """Re-pointing one symlink at another document's target affects both."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    target_a = config_dir / "target-a.json"
    target_b = config_dir / "target-b.json"
    _write(target_a, '{"managed": "a"}')
    _write(target_b, '{"managed": "b"}')
    base_a = config_dir / "base-a.json"
    base_b = config_dir / "base-b.json"
    base_a.symlink_to("target-a.json")
    base_b.symlink_to("target-b.json")
    projection_a = tmp_path / "app-a.json"
    projection_b = tmp_path / "app-b.json"
    cfg = tmp_path / "insister.yaml"
    _write(
        cfg,
        f"""
documents:
  - name: a
    base: {base_a}
    projection: {projection_a}
  - name: b
    base: {base_b}
    projection: {projection_b}
watch:
  debounce_ms: 20
  reconcile_interval_seconds: 60
""",
    )

    controller = _TrackingController(load_config(cfg))
    thread = _run_controller(controller)
    try:
        assert _wait_for(
            lambda: (
                projection_a.exists()
                and projection_b.exists()
                and _load_json(projection_a).get("managed") == "a"
                and _load_json(projection_b).get("managed") == "b"
            )
        )

        _retarget(base_a, "target-b.json")
        assert _wait_for(lambda: _load_json(projection_a).get("managed") == "b")

        # The shared target now feeds both documents; both must react.
        _write(target_b, '{"managed": "b2"}')
        assert _wait_for(
            lambda: (
                _load_json(projection_a).get("managed") == "b2"
                and _load_json(projection_b).get("managed") == "b2"
            )
        )
    finally:
        _stop_controller(controller, thread)


def test_watcher_matches_symlink_target_on_another_configured_path(tmp_path: Path) -> None:
    """An event on a configured path must also match documents resolving to it."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shared = config_dir / "shared.json"
    target_b = config_dir / "target-b.json"
    _write(shared, '{"managed": "s1"}')
    _write(target_b, '{"managed": "t1"}')
    base_b = config_dir / "base-b.json"
    base_b.symlink_to("target-b.json")
    projection_a = tmp_path / "app-a.json"
    projection_b = tmp_path / "app-b.json"
    cfg = tmp_path / "insister.yaml"
    _write(
        cfg,
        f"""
documents:
  - name: a
    base: {shared}
    projection: {projection_a}
  - name: b
    base: {base_b}
    projection: {projection_b}
watch:
  debounce_ms: 20
  reconcile_interval_seconds: 60
""",
    )

    controller = _TrackingController(load_config(cfg))
    thread = _run_controller(controller)
    try:
        assert _wait_for(
            lambda: (
                projection_a.exists()
                and projection_b.exists()
                and _load_json(projection_a).get("managed") == "s1"
                and _load_json(projection_b).get("managed") == "t1"
            )
        )

        _retarget(base_b, "shared.json")
        assert _wait_for(lambda: _load_json(projection_b).get("managed") == "s1")

        # The event path is document A's configured path and document B's
        # current symlink target at the same time.
        _write(shared, '{"managed": "s2"}')
        assert _wait_for(
            lambda: (
                _load_json(projection_a).get("managed") == "s2"
                and _load_json(projection_b).get("managed") == "s2"
            )
        )
    finally:
        _stop_controller(controller, thread)


def test_watcher_ignores_stale_symlink_target(tmp_path: Path) -> None:
    """An event on the old target must not trigger an unnecessary reconciliation."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    target_a = config_dir / "target-a.json"
    target_b = config_dir / "target-b.json"
    _write(target_a, '{"managed": 1}')
    _write(target_b, '{"managed": 1}')
    base = config_dir / "base.json"
    base.symlink_to("target-a.json")
    projection = tmp_path / "app.json"
    cfg = tmp_path / "insister.yaml"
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

    controller = _TrackingController(load_config(cfg))
    thread = _run_controller(controller)
    try:
        assert _wait_for(lambda: projection.exists() and _load_json(projection)["managed"] == 1)

        _retarget(base, "target-b.json")
        _wait_idle(controller)
        controller.calls.clear()

        # The old target is no longer read by any document.
        _write(target_a, '{"managed": 2}')
        time.sleep(0.5)

        assert ("app", "watch") not in controller.calls
    finally:
        _stop_controller(controller, thread)
