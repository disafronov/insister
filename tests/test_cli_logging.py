"""Tests for the CLI structured-logging formatter."""

from __future__ import annotations

import logging

from insister.cli import _ContextFormatter


def _record(message: str, **extra: object) -> logging.LogRecord:
    record = logging.LogRecord(
        name="insister",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=(),
        exc_info=None,
    )
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_formatter_renders_message_without_context() -> None:
    formatter = _ContextFormatter("%(message)s")

    assert formatter.format(_record("controller_starting")) == "controller_starting"


def test_formatter_appends_structured_context() -> None:
    formatter = _ContextFormatter("%(message)s")

    rendered = formatter.format(
        _record("projection_reconciled", document="app", path="/shared/app.yaml")
    )

    assert rendered == ("projection_reconciled document=app path=/shared/app.yaml")


def test_formatter_includes_error_and_documents_fields() -> None:
    formatter = _ContextFormatter("%(message)s")

    rendered = formatter.format(
        _record("base_invalid", document="app", error="boom", documents=["a", "b"])
    )

    assert "error=boom" in rendered
    assert "documents=['a', 'b']" in rendered
