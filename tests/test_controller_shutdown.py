"""Regression tests for graceful shutdown of scheduled reconciliations."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from insister.config import load_config
from insister.controller import Controller


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_controller(tmp_path: Path, *, debounce_ms: int = 10) -> Controller:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    config = tmp_path / "insister.yaml"
    _write(base, '{"managed": 1}')
    _write(projection, '{"managed": 1}')
    _write(
        config,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
watch:
  debounce_ms: {debounce_ms}
  reconcile_interval_seconds: 60
""",
    )
    return Controller(load_config(config))


def _blocking_reconcile(
    started: threading.Event, release: threading.Event, finished: threading.Event
) -> object:
    def reconcile(name: str, *, reason: str) -> None:
        started.set()
        release.wait(timeout=10)
        finished.set()

    return reconcile


def test_stop_waits_for_active_scheduled_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _make_controller(tmp_path)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    monkeypatch.setattr(
        controller, "reconcile_document", _blocking_reconcile(started, release, finished)
    )

    controller._schedule("app")
    assert started.wait(timeout=2)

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
    assert finished.is_set()
    assert controller._pending == {}


def test_stop_waits_for_active_reconcile_after_timer_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _make_controller(tmp_path, debounce_ms=500)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    calls: list[str] = []

    def reconcile(name: str, *, reason: str) -> None:
        calls.append(name)
        started.set()
        release.wait(timeout=10)
        finished.set()

    monkeypatch.setattr(controller, "reconcile_document", reconcile)

    controller._schedule("app")
    assert started.wait(timeout=2)
    # Simulate a new filesystem event while reconciliation is still running:
    # this replaces the pending marker with a fresh timer.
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
    assert finished.is_set()
    assert calls == ["app"]
    assert controller._pending == {}


def test_run_waits_for_inflight_reconcile_before_returning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _make_controller(tmp_path)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    monkeypatch.setattr(
        controller, "reconcile_document", _blocking_reconcile(started, release, finished)
    )
    monkeypatch.setattr(controller, "_start_watch", lambda: None)
    monkeypatch.setattr(controller._observer, "stop", lambda: None)
    monkeypatch.setattr(controller._observer, "join", lambda timeout=None: None)

    def fake_reconcile_all(*, reason: str) -> dict[str, Exception | None]:
        if reason == "startup":
            controller._schedule("app")
        return {}

    monkeypatch.setattr(controller, "reconcile_all", fake_reconcile_all)

    run_done = threading.Event()
    returns: list[int] = []

    def runner() -> None:
        returns.append(controller.run())
        run_done.set()

    thread = threading.Thread(target=runner)
    thread.start()
    assert started.wait(timeout=2)

    controller.request_stop()
    try:
        assert not run_done.wait(timeout=0.2), "run returned while reconciliation was running"
    finally:
        release.set()
    assert run_done.wait(timeout=2)
    thread.join(timeout=2)
    assert finished.is_set()
    assert returns == [0]


def test_schedule_after_stop_does_not_start_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _make_controller(tmp_path)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    monkeypatch.setattr(
        controller, "reconcile_document", _blocking_reconcile(started, release, finished)
    )

    controller.stop()
    controller._schedule("app")

    assert controller._pending == {}
    assert not started.wait(timeout=0.2)


def test_concurrent_stop_calls_do_not_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _make_controller(tmp_path)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    monkeypatch.setattr(
        controller, "reconcile_document", _blocking_reconcile(started, release, finished)
    )

    controller._schedule("app")
    assert started.wait(timeout=2)

    barrier = threading.Barrier(2)

    def stopper() -> None:
        barrier.wait()
        controller.stop()

    threads = [threading.Thread(target=stopper) for _ in range(2)]
    for thread in threads:
        thread.start()
    try:
        for thread in threads:
            thread.join(timeout=0.2)
            assert thread.is_alive(), "stop returned while reconciliation was running"
    finally:
        release.set()
    for thread in threads:
        thread.join(timeout=2)
        assert not thread.is_alive()
    assert finished.is_set()
    assert controller._pending == {}
