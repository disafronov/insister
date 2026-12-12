"""Regression tests for preserving file attributes during atomic publication."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from insister.config import load_config
from insister.controller import Controller
from insister.fs import prepare_atomic_text


def _tmp_files(path: Path) -> list[Path]:
    return list(path.parent.glob(f".{path.name}.*.tmp"))


def test_prepare_preserves_special_mode_bits_across_chown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    projection = tmp_path / "projection.json"
    projection.write_text('{"old": 1}\n', encoding="utf-8")
    os.chmod(projection, 0o2750)
    real_chmod = os.chmod

    def fake_chown(path: Path, uid: int, gid: int) -> None:
        # A successful chown clears setuid/setgid bits on Linux.
        mode = os.stat(path).st_mode & 0o7777
        real_chmod(path, mode & ~0o6000)

    monkeypatch.setattr("insister.fs.os.chown", fake_chown)

    prepared = prepare_atomic_text(projection, '{"new": 2}\n')
    prepared.commit()

    assert projection.read_text(encoding="utf-8") == '{"new": 2}\n'
    assert projection.stat().st_mode & 0o7777 == 0o2750


def test_prepare_refuses_publication_when_mode_cannot_be_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    projection = tmp_path / "projection.json"
    projection.write_text('{"old": 1}\n', encoding="utf-8")
    os.chmod(projection, 0o640)

    def failing_chmod(path: Path, mode: int) -> None:
        raise OSError("chmod denied")

    monkeypatch.setattr("insister.fs.os.chmod", failing_chmod)

    with pytest.raises(OSError, match="mode"):
        prepare_atomic_text(projection, '{"new": 2}\n')

    assert projection.read_text(encoding="utf-8") == '{"old": 1}\n'
    assert projection.stat().st_mode & 0o7777 == 0o640
    assert _tmp_files(projection) == []


def test_prepare_tolerates_chmod_failure_when_mode_already_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    projection = tmp_path / "projection.json"
    projection.write_text('{"old": 1}\n', encoding="utf-8")
    os.chmod(projection, 0o600)

    def failing_chmod(path: Path, mode: int) -> None:
        raise OSError("chmod denied")

    monkeypatch.setattr("insister.fs.os.chmod", failing_chmod)

    prepared = prepare_atomic_text(projection, '{"new": 2}\n')
    prepared.commit()

    assert projection.read_text(encoding="utf-8") == '{"new": 2}\n'
    assert projection.stat().st_mode & 0o7777 == 0o600
    assert _tmp_files(projection) == []


def test_prepare_refuses_publication_when_owner_cannot_be_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    projection = tmp_path / "projection.json"
    projection.write_text('{"old": 1}\n', encoding="utf-8")

    def failing_chown(path: Path, uid: int, gid: int) -> None:
        raise OSError("chown denied")

    monkeypatch.setattr("insister.fs.os.chown", failing_chown)
    monkeypatch.setattr(
        "insister.fs._destination_attributes",
        lambda path: (0o600, projection.stat().st_uid + 1, projection.stat().st_gid),
    )

    with pytest.raises(OSError, match="uid"):
        prepare_atomic_text(projection, '{"new": 2}\n')

    assert projection.read_text(encoding="utf-8") == '{"old": 1}\n'
    assert _tmp_files(projection) == []


def test_prepare_tolerates_chown_failure_when_owner_already_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    projection = tmp_path / "projection.json"
    projection.write_text('{"old": 1}\n', encoding="utf-8")
    os.chmod(projection, 0o640)

    def failing_chown(path: Path, uid: int, gid: int) -> None:
        raise OSError("chown denied")

    monkeypatch.setattr("insister.fs.os.chown", failing_chown)

    prepared = prepare_atomic_text(projection, '{"new": 2}\n')
    prepared.commit()

    assert projection.read_text(encoding="utf-8") == '{"new": 2}\n'
    assert projection.stat().st_mode & 0o7777 == 0o640
    assert projection.stat().st_uid == os.getuid()


def test_controller_preserves_projection_when_attributes_cannot_be_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A projection that cannot keep its mode must not be replaced."""
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    config = tmp_path / "insister.yaml"
    base.write_text('{"managed": 2}\n', encoding="utf-8")
    projection.write_text('{"managed": 1, "user": "keep"}\n', encoding="utf-8")
    os.chmod(projection, 0o640)
    config.write_text(
        f"documents:\n  - name: app\n    base: {base}\n    projection: {projection}\n",
        encoding="utf-8",
    )

    def failing_chmod(path: Path, mode: int) -> None:
        raise OSError("chmod denied")

    monkeypatch.setattr("insister.fs.os.chmod", failing_chmod)

    controller = Controller(load_config(config))
    code = controller.run_once()

    assert code == 1
    assert controller._states["app"].last_success is False
    assert projection.read_text(encoding="utf-8") == '{"managed": 1, "user": "keep"}\n'
    assert projection.stat().st_mode & 0o7777 == 0o640
    assert _tmp_files(projection) == []


def test_controller_removes_only_stale_temp_files(tmp_path: Path) -> None:
    """A killed run leaves temp files; fresh ones may belong to another publisher."""
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    config = tmp_path / "insister.yaml"
    base.write_text('{"managed": 1}\n', encoding="utf-8")
    projection.write_text('{"managed": 1}\n', encoding="utf-8")
    config.write_text(
        f"documents:\n  - name: app\n    base: {base}\n    projection: {projection}\n",
        encoding="utf-8",
    )
    stale = projection.parent / f".{projection.name}.stale.tmp"
    fresh = projection.parent / f".{projection.name}.fresh.tmp"
    stale.write_text("old", encoding="utf-8")
    fresh.write_text("new", encoding="utf-8")
    old = time.time() - 2 * 60 * 60
    os.utime(stale, (old, old))

    assert Controller(load_config(config)).run_once() == 0

    assert not stale.exists()
    assert fresh.exists()
