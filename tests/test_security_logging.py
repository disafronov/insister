"""Regression tests for secret-safe error handling/logging."""

from __future__ import annotations

import logging
import traceback
from pathlib import Path

import pytest

from insister.cli import main
from insister.config import load_config
from insister.controller import Controller, ReconcileError
from insister.document import DocumentError, load_document

SECRET = "SUPER_SECRET_TOKEN_123"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_invalid_base_error_does_not_leak_secret(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    base = tmp_path / "base.yaml"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, f"token: {SECRET}\n: broken\n")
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
    assert SECRET not in caplog.text
    for record in caplog.records:
        assert SECRET not in str(record.getMessage())
        assert SECRET not in str(record.__dict__)
        if record.exc_info:
            formatted = "".join(traceback.format_exception(*record.exc_info))
            assert SECRET not in formatted


def test_parse_exception_and_traceback_do_not_leak_secret(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    _write(bad, f"password: {SECRET}\n: [\n")

    with pytest.raises(DocumentError) as excinfo:
        load_document(bad)

    exc = excinfo.value
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    assert SECRET not in str(exc)
    assert SECRET not in repr(exc)
    assert SECRET not in tb
    # Original parser exception must not be chained.
    assert exc.__cause__ is None


def test_cli_validate_does_not_leak_secret(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "config.yaml"
    _write(bad, f"documents: [\npassword: {SECRET}\n")

    code = main(["validate", "--config", str(bad)])
    captured = capsys.readouterr()

    assert code == 2
    assert SECRET not in captured.out
    assert SECRET not in captured.err


def test_json_parse_exception_does_not_leak_secret(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    _write(bad, '{"password": "' + SECRET + '", broken}')

    with pytest.raises(DocumentError) as excinfo:
        load_document(bad)

    exc = excinfo.value
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    assert SECRET not in str(exc)
    assert SECRET not in tb
    assert exc.__cause__ is None


def test_reconcile_exception_traceback_has_no_secret(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    projection = tmp_path / "projection.json"
    cfg = tmp_path / "insister.yaml"
    _write(base, '{"password": "' + SECRET + '", broken}')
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
    with pytest.raises(ReconcileError) as excinfo:
        controller.reconcile_document("app", reason="manual")

    exc = excinfo.value
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    assert SECRET not in str(exc)
    assert SECRET not in tb


def test_cli_validate_documents_does_not_leak_secret(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "config.yaml"
    base = tmp_path / "base.json"
    proj = tmp_path / "proj.json"
    _write(base, '{"password": "' + SECRET + '", broken}')
    _write(proj, '{"ok": true}')
    _write(
        bad,
        f"documents:\n  - name: app\n    base: {base}\n    projection: {proj}\n",
    )

    code = main(["validate", "--config", str(bad), "--documents"])
    captured = capsys.readouterr()

    assert code == 1
    assert SECRET not in captured.out
    assert SECRET not in captured.err
