"""Tests for document parsing and serialization."""

from __future__ import annotations

from pathlib import Path

import pytest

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


def test_accept_large_yaml_document_without_aliases() -> None:
    # Regression: an arbitrary expanded-node limit used to reject large but
    # ordinary documents. 100,001 values is one more than the removed limit.
    text = "items:\n" + "- 1\n" * 100_001
    data = parse_document_text(text, fmt="yaml", source="big")
    assert len(data["items"]) == 100_001


def test_accept_shared_yaml_alias_chain() -> None:
    # Regression: a compact acyclic alias chain expands to 2**depth logical
    # nodes, which the removed limit rejected. Sharing must be preserved.
    depth = 20
    lines = ["a0: &a0 [1]"]
    lines.extend(f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]" for i in range(1, depth + 1))
    data = parse_document_text("\n".join(lines), fmt="yaml", source="shared")
    assert data["a0"] == [1]
    assert data[f"a{depth}"][0] is data[f"a{depth - 1}"]
    assert data[f"a{depth}"][1] is data[f"a{depth - 1}"]


def test_shared_yaml_aliases_round_trip() -> None:
    text = "defaults: &d {a: [1, 2]}\nfirst: *d\nsecond: *d\n"
    data = parse_document_text(text, fmt="yaml", source="shared")
    dumped = dumps_document(data, fmt="yaml")
    assert parse_document_text(dumped, fmt="yaml", source="round-trip") == data
    # JSON serialization expands shared subtrees; it remains a valid document.
    json_text = dumps_document(data, fmt="json")
    assert parse_document_text(json_text, fmt="json", source="round-trip") == data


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
