"""Regression tests for bounded, coalesced scheduled reconciliation.

A burst of filesystem events must never stack one blocked thread per debounce
window behind a slow reconciliation. Per document, at most one scheduled pass
runs at a time and further events collapse into one follow-up pass that keeps
the debounce guarantee for the last observed event.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from insister.config import load_config
from insister.controller import Controller, DocumentState


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _load_json(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _make_controller(
    tmp_path: Path, *, debounce_ms: int = 0, documents: tuple[str, ...] = ("app",)
) -> Controller:
    lines = ["documents:"]
    for name in documents:
        base = tmp_path / f"{name}.base.json"
        projection = tmp_path / f"{name}.projection.json"
        _write(base, '{"managed": 1}')
        _write(projection, '{"managed": 1}')
        lines.extend(
            [
                f"  - name: {name}",
                f"    base: {base}",
                f"    projection: {projection}",
            ]
        )
    lines.extend(
        [
            "watch:",
            f"  debounce_ms: {debounce_ms}",
            "  reconcile_interval_seconds: 60",
        ]
    )
    config = tmp_path / "insister.yaml"
    _write(config, "\n".join(lines) + "\n")
    return Controller(load_config(config))


def test_repeated_events_during_running_pass_are_coalesced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _make_controller(tmp_path)
    started = threading.Event()
    release = threading.Event()
    follow_up_done = threading.Event()
    calls: list[str] = []

    def reconcile_locked(state: DocumentState, *, reason: str) -> None:
        calls.append(state.config.name)
        if len(calls) == 1:
            started.set()
            release.wait(timeout=10)
        else:
            follow_up_done.set()

    monkeypatch.setattr(controller, "_reconcile_locked", reconcile_locked)

    controller._schedule("app")
    assert started.wait(timeout=2)

    for _ in range(8):
        controller._schedule("app")

    # The burst is coalesced: one pass is executing, nothing else is queued
    # or blocked on the document lock.
    assert controller._running == {"app"}
    assert controller._pending == {}
    assert len(controller._active_reconciles) == 1

    release.set()
    assert follow_up_done.wait(timeout=5)
    # One running pass plus exactly one coalesced follow-up, not nine.
    assert calls == ["app", "app"]


def test_stop_drops_coalesced_follow_up_and_waits_for_running_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _make_controller(tmp_path)
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def reconcile_locked(state: DocumentState, *, reason: str) -> None:
        calls.append(state.config.name)
        started.set()
        release.wait(timeout=10)

    monkeypatch.setattr(controller, "_reconcile_locked", reconcile_locked)

    controller._schedule("app")
    assert started.wait(timeout=2)
    for _ in range(5):
        controller._schedule("app")

    stop_done = threading.Event()

    def stopper() -> None:
        controller.stop()
        stop_done.set()

    thread = threading.Thread(target=stopper)
    thread.start()
    try:
        assert not stop_done.wait(timeout=0.2), "stop returned while reconciliation was running"
    finally:
        release.set()
    assert stop_done.wait(timeout=2)
    thread.join(timeout=2)

    # Shutdown is bounded by the in-flight pass: the coalesced follow-up is
    # dropped instead of being drained.
    assert calls == ["app"]
    assert controller._pending == {}
    assert controller._running == set()
    assert controller._dirty == {}


def test_watch_pass_waits_behind_periodic_pass_without_piling_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _make_controller(tmp_path)
    periodic_started = threading.Event()
    release = threading.Event()
    watch_follow_up = threading.Event()
    reasons: list[str] = []

    def reconcile_locked(state: DocumentState, *, reason: str) -> None:
        reasons.append(reason)
        if reason == "periodic":
            periodic_started.set()
            release.wait(timeout=10)
        elif reasons.count("watch") == 2:
            watch_follow_up.set()

    monkeypatch.setattr(controller, "_reconcile_locked", reconcile_locked)

    direct = threading.Thread(target=lambda: controller.reconcile_all(reason="periodic"))
    direct.start()
    assert periodic_started.wait(timeout=2)

    controller._schedule("app")
    # The watch timer fired and its thread now waits for the document lock
    # held by the periodic pass.
    assert _wait_until(lambda: len(controller._active_reconciles) == 1)

    for _ in range(5):
        controller._schedule("app")
    # Only that one waiting thread exists; further events are coalesced.
    assert len(controller._active_reconciles) == 1
    assert controller._pending == {}

    release.set()
    direct.join(timeout=5)
    assert watch_follow_up.wait(timeout=5)
    # One blocked watch pass plus one coalesced follow-up; the periodic pass
    # is not suppressed and the duplicate follow-up is bounded.
    assert reasons == ["periodic", "watch", "watch"]


def test_last_event_during_running_pass_is_not_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _make_controller(tmp_path, debounce_ms=50)
    real_reconcile_locked = controller._reconcile_locked
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def reconcile_locked(state: DocumentState, *, reason: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            # Simulate a pass that completed before the last event was written.
            started.set()
            release.wait(timeout=10)
            return
        real_reconcile_locked(state, reason=reason)

    monkeypatch.setattr(controller, "_reconcile_locked", reconcile_locked)

    controller._schedule("app")
    assert started.wait(timeout=2)

    projection = tmp_path / "app.projection.json"
    _write(projection, '{"managed": 999, "user": true}')
    # Deliver the filesystem event for that write while the pass is blocked.
    controller._schedule("app")
    release.set()

    # The event observed during the running pass must trigger the follow-up
    # pass that converges the projection to the final filesystem state.
    assert _wait_until(lambda: _load_json(projection).get("managed") == 1)
    assert _load_json(projection) == {"managed": 1, "user": True}


def test_independent_document_progresses_while_other_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _make_controller(tmp_path, documents=("a", "b"))
    started_a = threading.Event()
    release_a = threading.Event()
    b_done = threading.Event()

    def reconcile_locked(state: DocumentState, *, reason: str) -> None:
        if state.config.name == "a":
            started_a.set()
            release_a.wait(timeout=10)
        else:
            b_done.set()

    monkeypatch.setattr(controller, "_reconcile_locked", reconcile_locked)

    controller._schedule("a")
    assert started_a.wait(timeout=2)
    controller._schedule("b")
    # Per-document single-flight must not serialize independent documents.
    assert b_done.wait(timeout=2)

    release_a.set()
