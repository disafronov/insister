"""Regression tests for secret-safe error handling/logging."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from insister.config import load_config
from insister.controller import Controller


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_invalid_base_error_does_not_leak_secret(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "SUPER_SECRET_TOKEN_123"
    base = tmp_path / "base.yaml"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    # Invalid YAML with a secret-looking value in content.
    _write(base, f"token: {secret}\n: broken\n")
    _write(projection, '{"ok": true}')
    _write(
        cfg,
        f"""
documents:
  - name: app
    base: {base}
    projection: {projection}
""",
    )

    controller = Controller(load_config(cfg))
    with caplog.at_level(logging.ERROR):
        code = controller.run_once()

    assert code == 1
    assert secret not in caplog.text
    for record in caplog.records:
        assert secret not in str(record.__dict__)
