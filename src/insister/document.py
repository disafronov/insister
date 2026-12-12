"""Document loading, serialization, and semantic comparison."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import json5
import yaml

from insister.merge import _json_equal, _validate_document

JsonValue = Any

SUPPORTED_SUFFIXES = {".json": "json", ".json5": "json5", ".yaml": "yaml", ".yml": "yaml"}
MAX_YAML_NODES = 100_000


class DocumentError(ValueError):
    """Raised when a document cannot be parsed or is unsupported."""


def detect_format(path: Path) -> str:
    """Detect document format from file suffix."""
    fmt = SUPPORTED_SUFFIXES.get(path.suffix.lower())
    if fmt is None:
        raise DocumentError(
            f"Unsupported document format for {path.name!r}; supported: .json, .json5, .yaml, .yml"
        )
    return fmt


def _json_object_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise DocumentError("Duplicate JSON object key")
        obj[key] = value
    return obj


def _safe_json_error(exc: Exception) -> str:
    """Return a sanitized JSON/JSON5 parse error without raw content."""
    if isinstance(exc, json.JSONDecodeError):
        # msg is a parser category, not document content.
        return f"{exc.msg} (line {exc.lineno}, column {exc.colno})"
    # Do not include parser-provided message text; it may contain config fragments.
    return type(exc).__name__


def _load_json(text: str, *, json5_mode: bool) -> JsonValue:
    try:
        if json5_mode:
            # json5.loads accepts object_pairs_hook at runtime, but its type
            # stubs do not declare the hook argument.
            return json5.loads(text, object_pairs_hook=_json_object_pairs_hook)  # type: ignore[arg-type]
        return json.loads(text, object_pairs_hook=_json_object_pairs_hook)
    except DocumentError:
        # Our own validation errors (no raw parser fragment).
        raise
    except Exception as exc:
        kind = "JSON5" if json5_mode else "JSON"
        # Chain suppressed: original parser exception may contain document fragments.
        raise DocumentError(f"Invalid {kind} document: {_safe_json_error(exc)}") from None


class _DuplicateKeySafeLoader(yaml.SafeLoader):
    """YAML loader that rejects duplicate mapping keys."""


def _construct_mapping(
    loader: _DuplicateKeySafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[str, Any]:
    mapping: dict[str, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise DocumentError(
                f"Unsupported non-string YAML mapping key (type {type(key).__name__})"
            )
        if key in mapping:
            raise DocumentError("Duplicate YAML mapping key")
        value = loader.construct_object(value_node, deep=deep)
        mapping[key] = value
    return mapping


_DuplicateKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping,
)


def _safe_yaml_error(exc: Exception) -> str:
    """Return a sanitized YAML parse error without raw content."""
    if isinstance(exc, yaml.MarkedYAMLError):
        mark = exc.problem_mark or exc.context_mark
        if mark is not None:
            return f"parse error (line {mark.line + 1}, column {mark.column + 1})"
        return "parse error"
    # Do not include parser-provided message text; it may contain config fragments.
    return type(exc).__name__


def _check_yaml_expansion(data: JsonValue) -> None:
    """Bound the logical tree size before recursive processing of YAML aliases."""
    sizes: dict[int, int] = {}
    active: set[int] = set()

    def count(value: JsonValue) -> int:
        if not isinstance(value, (dict, list)):
            return 1
        identity = id(value)
        if identity in active:
            raise DocumentError("YAML aliases form a cyclic structure")
        if identity in sizes:
            return sizes[identity]
        active.add(identity)
        size = 1
        children = value.values() if isinstance(value, dict) else value
        for child in children:
            size += count(child)
            if size > MAX_YAML_NODES:
                raise DocumentError(f"YAML document exceeds {MAX_YAML_NODES} expanded nodes")
        active.remove(identity)
        sizes[identity] = size
        return size

    count(data)


def _load_yaml(text: str) -> JsonValue:
    try:
        loader = _DuplicateKeySafeLoader(text)
        try:
            # Some PyYAML loader methods are untyped, but their runtime API is stable.
            # Reject empty streams explicitly: an empty or comment-only file is
            # not an explicit null document and must not wipe a valid Projection.
            if not loader.check_data():  # type: ignore[no-untyped-call]
                raise DocumentError("Document is empty")
            data = loader.get_data()
            # Reject multi-document YAML streams explicitly.
            if loader.check_data():  # type: ignore[no-untyped-call]
                raise DocumentError("YAML multi-document streams are not supported")
        finally:
            loader.dispose()
        _check_yaml_expansion(data)
    except DocumentError:
        raise
    except yaml.YAMLError as exc:
        # Chain suppressed: original parser exception may contain document fragments.
        raise DocumentError(f"Invalid YAML document: {_safe_yaml_error(exc)}") from None
    except Exception as exc:
        raise DocumentError(f"Invalid YAML document: {_safe_yaml_error(exc)}") from None
    return data


def parse_document_text(text: str, *, fmt: str, source: str = "<document>") -> JsonValue:
    """Parse document text into a JSON-compatible Python value."""
    if fmt == "json":
        data = _load_json(text, json5_mode=False)
    elif fmt == "json5":
        data = _load_json(text, json5_mode=True)
    elif fmt == "yaml":
        data = _load_yaml(text)
    else:
        raise DocumentError(f"Unsupported format: {fmt!r}")

    try:
        _validate_document(data, name=source)
    except ValueError as exc:
        raise DocumentError(str(exc)) from exc
    return data


def load_document(path: Path) -> JsonValue:
    """Load and validate a structured document from disk."""
    fmt = detect_format(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise DocumentError(f"Cannot read {path}: {exc}") from exc

    if text == "":
        raise DocumentError(f"Document is empty: {path}")
    return parse_document_text(text, fmt=fmt, source=str(path))


def dumps_document(data: JsonValue, *, fmt: str) -> str:
    """Serialize a JSON-compatible value to the requested format."""
    _validate_document(data, name="document")
    if fmt == "json":
        return json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if fmt == "json5":
        # JSON5 is a superset of JSON; emit JSON (valid JSON5) for stability.
        return json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if fmt == "yaml":
        dumped = yaml.safe_dump(
            data,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
            width=100,
        )
        if not dumped.endswith("\n"):
            dumped += "\n"
        return dumped
    raise DocumentError(f"Unsupported format: {fmt!r}")


def semantically_equal(left: JsonValue, right: JsonValue) -> bool:
    """Return True when two documents are semantically identical."""
    return _json_equal(left, right)
