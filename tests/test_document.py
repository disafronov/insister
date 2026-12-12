"""Tests for document parsing and serialization."""

from __future__ import annotations

from pathlib import Path

import pytest

from insister import document
from insister.document import DocumentError, dumps_document, load_document, parse_document_text


def test_load_json_document(tmp_path: Path) -> None:
    path = tmp_path / "a.json"
    path.write_text('{"a": 1, "b": [true, null]}', encoding="utf-8")
    assert load_document(path) == {"a": 1, "b": [True, None]}


def test_load_json5_document(tmp_path: Path) -> None:
    path = tmp_path / "a.json5"
    path.write_text("{a: 1, // comment\n b: 2,}", encoding="utf-8")
    assert load_document(path) == {"a": 1, "b": 2}


def test_load_yaml_document(tmp_path: Path) -> None:
    path = tmp_path / "a.yaml"
    path.write_text("a: 1\nb:\n  - true\n  - null\n", encoding="utf-8")
    assert load_document(path) == {"a": 1, "b": [True, None]}


def test_reject_duplicate_json_keys(tmp_path: Path) -> None:
    path = tmp_path / "a.json"
    path.write_text('{"a": 1, "a": 2}', encoding="utf-8")
    with pytest.raises(DocumentError, match=r"Duplicate"):
        load_document(path)


def test_reject_duplicate_yaml_keys(tmp_path: Path) -> None:
    path = tmp_path / "a.yaml"
    path.write_text("a: 1\na: 2\n", encoding="utf-8")
    with pytest.raises(DocumentError, match=r"Duplicate"):
        load_document(path)


def test_reject_non_string_yaml_key(tmp_path: Path) -> None:
    path = tmp_path / "a.yaml"
    path.write_text("1: two\n", encoding="utf-8")
    with pytest.raises(DocumentError, match=r"non-string"):
        load_document(path)


def test_reject_unsupported_yaml_tag(tmp_path: Path) -> None:
    path = tmp_path / "a.yaml"
    path.write_text("a: !!python/tuple [1, 2]\n", encoding="utf-8")
    with pytest.raises(DocumentError):
        load_document(path)


def test_reject_yaml_datetime_as_ambiguous() -> None:
    # PyYAML parses timestamps into datetime objects, which are not JSON-compatible.
    with pytest.raises(DocumentError, match=r"unsupported|datetime"):
        parse_document_text("a: 2024-01-01\n", fmt="yaml", source="test")


def test_reject_non_finite_numbers() -> None:
    with pytest.raises(DocumentError, match=r"non-finite|unsupported"):
        parse_document_text("a: .inf\n", fmt="yaml", source="test")


def test_reject_multi_document_yaml() -> None:
    with pytest.raises(DocumentError, match=r"multi-document"):
        parse_document_text("---\na: 1\n---\nb: 2\n", fmt="yaml", source="test")


@pytest.mark.parametrize("text", ["", "# comment only\n", "   \n\n"])
def test_reject_empty_yaml_document(text: str) -> None:
    # An empty stream must not be interpreted as an explicit null document:
    # an empty Base would otherwise wipe a valid Projection.
    with pytest.raises(DocumentError, match=r"empty"):
        parse_document_text(text, fmt="yaml", source="test")


def test_allow_explicit_yaml_null_document() -> None:
    assert parse_document_text("null\n", fmt="yaml", source="test") is None


def test_dump_yaml_round_trip() -> None:
    data = {"a": 1, "b": [True, None, "x"]}
    text = dumps_document(data, fmt="yaml")
    assert parse_document_text(text, fmt="yaml", source="rt") == data


def test_reject_yaml_alias_expansion() -> None:
    lines = ["a0: &a0 [1]"]
    lines.extend(f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]" for i in range(1, 17))
    with pytest.raises(DocumentError, match=r"expanded nodes"):
        parse_document_text("\n".join(lines), fmt="yaml")


def test_yaml_alias_expansion_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "a: &a [1]\nb: *a"
    monkeypatch.setattr(document, "MAX_YAML_NODES", 5)
    assert parse_document_text(text, fmt="yaml") == {"a": [1], "b": [1]}
    monkeypatch.setattr(document, "MAX_YAML_NODES", 4)
    with pytest.raises(DocumentError, match=r"expanded nodes"):
        parse_document_text(text, fmt="yaml")


def test_reject_recursive_yaml_alias() -> None:
    with pytest.raises(DocumentError, match=r"cyclic"):
        parse_document_text("a: &a [*a]", fmt="yaml")


def test_ordinary_yaml_aliases_are_supported() -> None:
    text = "defaults: &defaults {a: 1, b: [2, 3]}\nfirst: *defaults\nsecond: *defaults\n"
    assert parse_document_text(text, fmt="yaml") == {
        "defaults": {"a": 1, "b": [2, 3]},
        "first": {"a": 1, "b": [2, 3]},
        "second": {"a": 1, "b": [2, 3]},
    }
