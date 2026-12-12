"""Regression tests for readiness-file path handling and removal failures."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from insister.cli import _remove_readiness_file
from insister.cli import main as cli_main
from insister.controller import Controller


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _load_json(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _write_config(tmp_path: Path, base_value: str | None = None) -> tuple[Path, Path, Path]:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    config = tmp_path / "insister.yaml"
    _write(base, '{"managed": 1}')
    _write(projection, '{"managed": 999, "user": "keep"}')
    if base_value is None:
        base_value = str(base)
    _write(
        config,
        f"""
documents:
  - name: app
    base: {base_value}
    projection: {projection}
""",
    )
    return config, base, projection


def _snapshot(*paths: Path) -> dict[Path, tuple[bytes, int]]:
    return {path: (path.read_bytes(), path.stat().st_mode) for path in paths}


def _assert_snapshot(snapshot: dict[Path, tuple[bytes, int]]) -> None:
    for path, (content, mode) in snapshot.items():
        assert path.exists(), f"{path} was removed"
        assert path.read_bytes() == content, f"{path} content changed"
        assert path.stat().st_mode == mode, f"{path} mode changed"


@pytest.mark.parametrize("overlap", ["config", "base", "projection"])
def test_readiness_file_overlap_is_rejected_without_modifying_files(
    tmp_path: Path, overlap: str
) -> None:
    config, base, projection = _write_config(tmp_path)
    readiness = {"config": config, "base": base, "projection": projection}[overlap]
    before = _snapshot(config, base, projection)

    code = cli_main(
        ["reconcile", "--config", str(config), "--once", "--readiness-file", str(readiness)]
    )

    assert code == 2
    _assert_snapshot(before)


def test_readiness_file_relative_path_overlap_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, base, projection = _write_config(tmp_path)
    before = _snapshot(config, base, projection)
    monkeypatch.chdir(tmp_path)

    code = cli_main(["reconcile", "--config", str(config), "--once", "--readiness-file", base.name])

    assert code == 2
    _assert_snapshot(before)


def test_readiness_file_dotdot_alias_overlap_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    base_value = str(tmp_path / "sub" / ".." / "base.json")
    config, base, projection = _write_config(tmp_path, base_value=base_value)
    before = _snapshot(config, base, projection)

    code = cli_main(["reconcile", "--config", str(config), "--once", "--readiness-file", str(base)])

    assert code == 2
    _assert_snapshot(before)


def test_readiness_file_symlink_overlap_is_rejected(tmp_path: Path) -> None:
    config, base, projection = _write_config(tmp_path)
    readiness = tmp_path / "ready-link"
    readiness.symlink_to(base)
    before = _snapshot(config, base, projection)

    code = cli_main(
        ["reconcile", "--config", str(config), "--once", "--readiness-file", str(readiness)]
    )

    assert code == 2
    assert readiness.is_symlink()
    assert readiness.resolve() == base.resolve()
    _assert_snapshot(before)


def test_readiness_file_hardlink_overlap_is_rejected(tmp_path: Path) -> None:
    config, base, projection = _write_config(tmp_path)
    readiness = tmp_path / "ready-hardlink"
    os.link(base, readiness)
    before = _snapshot(config, base, projection)

    code = cli_main(
        ["reconcile", "--config", str(config), "--once", "--readiness-file", str(readiness)]
    )

    assert code == 2
    assert os.path.samefile(readiness, base)
    _assert_snapshot(before)


def test_remove_readiness_file_reports_failure(tmp_path: Path) -> None:
    readiness = tmp_path / "ready"
    readiness.mkdir()

    assert _remove_readiness_file(readiness) is False
    assert readiness.is_dir()


@pytest.mark.parametrize("overlap", ["base", "projection"])
def test_invalid_config_does_not_remove_overlapping_readiness_path(
    tmp_path: Path, overlap: str
) -> None:
    """An invalid configuration must not make the readiness path destructive.

    The document paths are valid, but the configuration is rejected for another
    reason. Since the configured paths cannot be validated when loading fails,
    the readiness path must be left untouched even if it matches Base or
    Projection.
    """
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    config = tmp_path / "insister.yaml"
    _write(base, '{"managed": 1}')
    _write(projection, '{"managed": 999, "user": "keep"}')
    _write(
        config,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
watch:
  debounce_ms: -1
""",
    )
    readiness = {"base": base, "projection": projection}[overlap]
    before = _snapshot(config, base, projection)

    code = cli_main(
        ["reconcile", "--config", str(config), "--once", "--readiness-file", str(readiness)]
    )

    assert code == 2
    _assert_snapshot(before)


def test_health_accepts_regular_readiness_file(tmp_path: Path) -> None:
    readiness = tmp_path / "ready"
    readiness.write_text("ready\n", encoding="utf-8")

    assert cli_main(["health", "--readiness-file", str(readiness)]) == 0


def test_health_accepts_symlink_to_regular_readiness_file(tmp_path: Path) -> None:
    target = tmp_path / "ready-target"
    target.write_text("ready\n", encoding="utf-8")
    readiness = tmp_path / "ready"
    readiness.symlink_to(target)

    assert cli_main(["health", "--readiness-file", str(readiness)]) == 0


def test_health_rejects_directory(tmp_path: Path) -> None:
    readiness = tmp_path / "ready"
    readiness.mkdir()

    assert cli_main(["health", "--readiness-file", str(readiness)]) == 1


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="mkfifo is not available")
def test_health_rejects_non_regular_file(tmp_path: Path) -> None:
    readiness = tmp_path / "ready"
    os.mkfifo(readiness)

    assert cli_main(["health", "--readiness-file", str(readiness)]) == 1


def test_partial_readiness_write_is_removed_when_not_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that creates the marker and then fails must not leave it behind.

    The readiness contract is existence-based, so a partially written marker is
    still reported as ready. If the controller becomes not ready afterwards, the
    marker must be removed even though publication never succeeded.
    """
    config, _, _ = _write_config(tmp_path)
    readiness = tmp_path / "ready"
    attempted = threading.Event()
    real_write = Path.write_text

    def failing_write(
        self: Path,
        data: str,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> int:
        if self == readiness:
            # Simulate a failed write that already created the marker.
            real_write(self, "rea", encoding, errors, newline)
            attempted.set()
            raise OSError("write failed after creating the marker")
        return real_write(self, data, encoding, errors, newline)

    monkeypatch.setattr(Path, "write_text", failing_write)

    def fake_run(self: Controller) -> int:
        self.reconcile_all(reason="startup")
        assert self.ready
        assert attempted.wait(timeout=5)
        # Simulate a failed reconciliation after the marker was left behind.
        state = self._states["app"]
        state.last_success = False
        self._refresh_ready()
        deadline = time.time() + 5
        while readiness.exists() and time.time() < deadline:
            time.sleep(0.01)
        assert not readiness.exists()
        self.stop()
        return 0

    monkeypatch.setattr(Controller, "run", fake_run)

    code = cli_main(["reconcile", "--config", str(config), "--readiness-file", str(readiness)])

    assert code == 0
    assert not readiness.exists()


def test_readiness_write_is_retried_after_transient_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, _ = _write_config(tmp_path)
    readiness = tmp_path / "ready"
    attempts = 0
    written = threading.Event()
    real_write = Path.write_text

    def flaky_write(
        self: Path,
        data: str,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> int:
        nonlocal attempts
        if self == readiness:
            attempts += 1
            if attempts == 1:
                raise OSError("temporarily unavailable")
            result = real_write(self, data, encoding, errors, newline)
            written.set()
            return result
        return real_write(self, data, encoding, errors, newline)

    monkeypatch.setattr(Path, "write_text", flaky_write)

    def fake_run(self: Controller) -> int:
        self.reconcile_all(reason="startup")
        assert self.ready
        assert written.wait(timeout=5)
        # The marker exists while the controller runs.
        assert readiness.read_text(encoding="utf-8") == "ready\n"
        self.stop()
        return 0

    monkeypatch.setattr(Controller, "run", fake_run)

    code = cli_main(["reconcile", "--config", str(config), "--readiness-file", str(readiness)])

    assert code == 0
    assert attempts >= 2
    assert not readiness.exists()


def test_exit_cleanup_retries_readiness_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, _ = _write_config(tmp_path)
    readiness = tmp_path / "ready"
    attempts = 0
    real_unlink = Path.unlink

    def flaky_unlink(self: Path, missing_ok: bool = False) -> None:
        nonlocal attempts
        if self == readiness and self.exists():
            attempts += 1
            if attempts == 1:
                raise OSError("temporarily busy")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)

    def fake_run(self: Controller) -> int:
        _write(readiness, "ready\n")
        return 0

    monkeypatch.setattr(Controller, "run", fake_run)

    code = cli_main(["reconcile", "--config", str(config), "--readiness-file", str(readiness)])

    assert code == 0
    assert attempts >= 2
    assert not readiness.exists()


def test_readiness_removal_is_retried_until_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, _ = _write_config(tmp_path)
    readiness = tmp_path / "ready"
    attempts = 0
    removed = threading.Event()
    real_unlink = Path.unlink

    def flaky_unlink(self: Path, missing_ok: bool = False) -> None:
        nonlocal attempts
        if self == readiness and self.exists():
            attempts += 1
            if attempts == 1:
                raise OSError("temporarily busy")
            real_unlink(self, missing_ok=missing_ok)
            removed.set()
            return
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)

    def fake_run(self: Controller) -> int:
        self.reconcile_all(reason="startup")
        assert self.ready
        deadline = time.time() + 5
        while not readiness.exists() and time.time() < deadline:
            time.sleep(0.01)
        assert readiness.exists()
        # Force a transition to not-ready while the readiness publisher runs.
        state = self._states["app"]
        state.last_success = False
        self._refresh_ready()
        assert removed.wait(timeout=5)
        self.stop()
        return 0

    monkeypatch.setattr(Controller, "run", fake_run)

    code = cli_main(["reconcile", "--config", str(config), "--readiness-file", str(readiness)])

    assert code == 0
    assert attempts >= 2
    assert not readiness.exists()


def test_startup_fails_when_stale_readiness_cannot_be_removed(tmp_path: Path) -> None:
    config, _, projection = _write_config(tmp_path)
    readiness = tmp_path / "ready"
    readiness.mkdir()
    projection_before = projection.read_bytes()

    code = cli_main(
        ["reconcile", "--config", str(config), "--once", "--readiness-file", str(readiness)]
    )

    assert code == 1
    assert readiness.is_dir()
    assert projection.read_bytes() == projection_before
    assert _load_json(projection) == {"managed": 999, "user": "keep"}


def test_dry_run_requires_once(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config, _base, _projection = _write_config(tmp_path)

    code = cli_main(["reconcile", "--config", str(config), "--dry-run"])

    assert code == 2
    assert "--dry-run requires --once" in capsys.readouterr().err


def test_dry_run_does_not_touch_projection_or_readiness(tmp_path: Path) -> None:
    config, _base, projection = _write_config(tmp_path)
    readiness = tmp_path / "ready"

    code = cli_main(
        [
            "reconcile",
            "--config",
            str(config),
            "--once",
            "--dry-run",
            "--readiness-file",
            str(readiness),
        ]
    )

    assert code == 0
    assert not readiness.exists()
    assert _load_json(projection) == {"managed": 999, "user": "keep"}
