"""Reconciliation engine.

This module implements the declarative reconciliation contract:

    Projection = Reconcile(Base, Projection, Policy)

It uses ``deepmerge`` as the merge engine for type dispatch/fallback handling,
while providing path-aware strategies for Base precedence and array union
semantics required by the Insister contract.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from deepmerge import Merger

from insister.jsonptr import is_prefix, parse_json_pointer, pointer_tokens_to_string

StrategyName = str
JsonValue = Any


@dataclass(frozen=True)
class MergePolicy:
    """Policy controlling merge strategy selection.

    ``overrides`` selects ``union``/``replace`` per JSON Pointer path.
    ``merge_keys`` selects identity-based array merging: the pointer must
    address an array of objects, and the value names the field used to match
    managed elements to existing ones (for example ``{"/servers": "id"}``).
    """

    overrides: dict[str, StrategyName] = field(default_factory=dict)
    merge_keys: dict[str, str] = field(default_factory=dict)

    def normalized_overrides(self) -> dict[tuple[str, ...], StrategyName]:
        """Return validated overrides keyed by JSON Pointer tokens."""
        normalized: dict[tuple[str, ...], StrategyName] = {}
        for raw_path, strategy in self.overrides.items():
            tokens = parse_json_pointer(raw_path)
            if strategy not in {"union", "replace"}:
                raise ValueError(
                    f"Invalid merge strategy {strategy!r} for path {raw_path!r}: "
                    "supported strategies are 'union' and 'replace'"
                )
            if tokens in normalized:
                raise ValueError(f"Duplicate override for JSON Pointer {raw_path!r}")
            normalized[tokens] = strategy

        # Reject contradictory/unreachable nested overrides under a replaced parent.
        paths = sorted(normalized)
        for i, parent in enumerate(paths):
            if normalized[parent] != "replace":
                continue
            for child in paths[i + 1 :]:
                if is_prefix(parent, child) and child != parent:
                    parent_s = pointer_tokens_to_string(parent)
                    child_s = pointer_tokens_to_string(child)
                    raise ValueError(
                        f"Contradictory or unreachable override: {child_s!r} is nested under "
                        f"replace override {parent_s!r}"
                    )
        return normalized

    def normalized_merge_keys(self) -> dict[tuple[str, ...], str]:
        """Return validated merge keys keyed by JSON Pointer tokens."""
        normalized: dict[tuple[str, ...], str] = {}
        for raw_path, key in self.merge_keys.items():
            tokens = parse_json_pointer(raw_path)
            if not isinstance(key, str) or not key:
                raise ValueError(
                    f"Invalid merge key {key!r} for path {raw_path!r}: must be a non-empty string"
                )
            if tokens in normalized:
                raise ValueError(f"Duplicate merge_keys entry for JSON Pointer {raw_path!r}")
            normalized[tokens] = key
        return normalized

    def validated(
        self,
    ) -> tuple[dict[tuple[str, ...], StrategyName], dict[tuple[str, ...], str]]:
        """Return normalized overrides and merge keys after cross-validation."""
        overrides = self.normalized_overrides()
        merge_keys = self.normalized_merge_keys()
        _validate_policy_consistency(overrides, merge_keys)
        return overrides, merge_keys


def _is_bool(value: object) -> bool:
    """Return True for real booleans (not ints)."""
    return isinstance(value, bool)


def _is_number(value: object) -> bool:
    """Return True for finite int/float numbers, excluding booleans."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_scalar(value: object) -> bool:
    return value is None or _is_bool(value) or _is_number(value) or isinstance(value, str)


def _json_equal(left: JsonValue, right: JsonValue) -> bool:  # noqa: PLR0911
    """Structural equality with bool/numeric distinction."""
    if _is_bool(left) or _is_bool(right):
        return type(left) is bool and type(right) is bool and left == right

    if _is_number(left) and _is_number(right):
        # bool already excluded; compare numeric value but keep int/float normal Python equality.
        return bool(left == right)

    if isinstance(left, str) and isinstance(right, str):
        return left == right

    if left is None and right is None:
        return True

    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return False
        return all(_json_equal(a, b) for a, b in zip(left, right, strict=True))

    if isinstance(left, dict) and isinstance(right, dict):
        if left.keys() != right.keys():
            return False
        return all(_json_equal(left[key], right[key]) for key in left)

    return False


def _freeze(value: JsonValue) -> tuple[object, ...]:
    """Return a hashable key consistent with :func:`_json_equal` semantics."""
    if value is None:
        return ("null",)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (int, float)):
        # bool is handled above; _json_equal compares int and float numerically.
        return ("number", value)
    if isinstance(value, str):
        return ("string", value)
    if isinstance(value, list):
        return ("array", tuple(_freeze(item) for item in value))
    if isinstance(value, dict):
        return ("object", tuple(sorted((key, _freeze(item)) for key, item in value.items())))
    raise TypeError(f"Unsupported value type: {type(value).__name__}")


def _array_union(base_list: list[JsonValue], projection_list: list[JsonValue]) -> list[JsonValue]:
    """Union arrays by keeping projection items and appending missing base items."""
    # Preserve existing projection elements (including duplicates) and order.
    merged = list(projection_list)
    # Hash-based membership keeps reconciliation linear in array sizes. Values
    # are already validated as JSON-compatible by reconcile().
    seen = {_freeze(item) for item in merged}
    for item in base_list:
        key = _freeze(item)
        if key not in seen:
            merged.append(copy.deepcopy(item))
            seen.add(key)
    return merged


def _array_merge_by_key(
    config: Merger,
    path: list[object],
    projection_list: list[JsonValue],
    managed_list: list[JsonValue],
    key: str,
) -> list[JsonValue]:
    """Union arrays of objects, matching managed elements by an identity key.

    Managed elements are matched to the first projection element carrying the
    same key value and merged recursively (managed fields win). Unmatched
    projection elements are preserved in place. Unmatched managed elements are
    appended in managed order. Duplicate projection elements are preserved.
    """
    merged = list(projection_list)
    positions: dict[tuple[object, ...], int] = {}
    for index, item in enumerate(merged):
        if isinstance(item, dict) and key in item and _is_scalar(item[key]):
            positions.setdefault(_freeze(item[key]), index)

    for managed in managed_list:
        identity = _freeze(managed[key])
        target = positions.get(identity)
        if target is None:
            positions[identity] = len(merged)
            merged.append(copy.deepcopy(managed))
        else:
            merged[target] = config.value_strategy(
                [*path, target], merged[target], copy.deepcopy(managed)
            )
    return merged


def _strategy_for_path(
    overrides: dict[tuple[str, ...], StrategyName],
    path: tuple[str, ...],
    base_value: JsonValue,
) -> StrategyName:
    """Resolve the effective strategy for a concrete path."""
    strategy = overrides.get(path)
    if strategy is None:
        # Defaults: objects/arrays union, scalars replace.
        return "replace" if _is_scalar(base_value) else "union"

    # Validate strategy/type compatibility.
    if _is_scalar(base_value):
        if strategy != "replace":
            raise ValueError(
                f"Invalid strategy {strategy!r} for scalar value at JSON Pointer "
                f"{pointer_tokens_to_string(path)!r}; scalars support only 'replace'"
            )
        return strategy

    if strategy not in {"union", "replace"}:
        raise ValueError(f"Invalid strategy {strategy!r}")
    return strategy


def _lookup_base_path(base: JsonValue, path: tuple[str, ...]) -> tuple[bool, JsonValue]:
    """Return (found, value) for a JSON Pointer token path in base."""
    current = base
    for token in path:
        if isinstance(current, dict):
            if token not in current:
                return False, None
            current = current[token]
        elif isinstance(current, list):
            # Array descendants by index are not supported as merge-policy targets.
            return False, None
        else:
            return False, None
    return True, current


def _validate_overrides_against_base(
    overrides: dict[tuple[str, ...], StrategyName], base: JsonValue
) -> None:
    """Validate overrides against Base regardless of Projection contents."""
    for path in overrides:
        found, value = _lookup_base_path(base, path)
        if not found:
            # Override targets a path absent from Base; it has no effect but keep
            # validation deterministic and reject scalar-union by static rule only when known.
            # Unknown targets are validated structurally by path syntax; runtime no-op.
            continue
        _strategy_for_path(overrides, path, value)


def _validate_policy_consistency(
    overrides: dict[tuple[str, ...], StrategyName],
    merge_keys: dict[tuple[str, ...], str],
) -> None:
    """Reject merge_keys that can never take effect because of a replace override."""
    for path in merge_keys:
        for parent, strategy in overrides.items():
            if strategy == "replace" and is_prefix(parent, path):
                raise ValueError(
                    f"Contradictory merge_keys entry at "
                    f"{pointer_tokens_to_string(path)!r}: it is covered by "
                    f"replace override {pointer_tokens_to_string(parent)!r}"
                )


def _validate_merge_keys_against_base(
    merge_keys: dict[tuple[str, ...], str], base: JsonValue
) -> None:
    """Validate that every merge_keys target is a Base array of keyed objects."""
    for path, key in merge_keys.items():
        pointer = pointer_tokens_to_string(path)
        found, value = _lookup_base_path(base, path)
        if not found:
            raise ValueError(f"merge_keys path {pointer!r} is not present in Base")
        if not isinstance(value, list):
            raise ValueError(f"merge_keys path {pointer!r} must reference an array in Base")
        for index, item in enumerate(value):
            if not isinstance(item, dict):
                raise ValueError(
                    f"merge_keys path {pointer!r}: Base array element {index} is not an object"
                )
            if key not in item:
                raise ValueError(
                    f"merge_keys path {pointer!r}: Base array element {index} has no {key!r} key"
                )
            if not _is_scalar(item[key]):
                raise ValueError(
                    f"merge_keys path {pointer!r}: Base array element {index} key "
                    f"{key!r} must be a scalar"
                )


def _make_merger(
    overrides: dict[tuple[str, ...], StrategyName],
    merge_keys: dict[tuple[str, ...], str],
) -> Merger:
    """Create a deepmerge Merger with path-aware strategies.

    deepmerge terminology: ``base`` is the existing Projection value and ``nxt``
    is the managed Base value (the overlay that wins). ``path`` is threaded
    through nested dictionaries, which lets both ``overrides`` and ``merge_keys``
    resolve their JSON Pointer target.
    """

    def merge_dict(
        config: Merger, path: list[object], base: dict[str, JsonValue], nxt: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        # In deepmerge terms: base=projection(existing), nxt=base(managed).
        pointer = tuple(str(p) for p in path)
        strategy = _strategy_for_path(overrides, pointer, nxt)
        if strategy == "replace":
            return copy.deepcopy(nxt)

        # Union: preserve unmanaged keys from projection; enforce/merge keys from Base.
        result: dict[str, JsonValue] = copy.deepcopy(base)
        for key, nxt_value in nxt.items():
            child_path = [*path, key]
            if key not in result:
                result[key] = copy.deepcopy(nxt_value)
            else:
                result[key] = config.value_strategy(
                    child_path, result[key], copy.deepcopy(nxt_value)
                )
        return result

    def merge_list(
        config: Merger, path: list[object], base: list[JsonValue], nxt: list[JsonValue]
    ) -> list[JsonValue]:
        # base=projection(existing), nxt=base(managed)
        pointer = tuple(str(p) for p in path)
        strategy = _strategy_for_path(overrides, pointer, nxt)
        if strategy == "replace":
            return copy.deepcopy(nxt)
        merge_key = merge_keys.get(pointer)
        if merge_key is not None:
            return _array_merge_by_key(config, path, base, nxt, merge_key)
        # Union: keep projection elements, append missing mandatory base elements.
        # Without a merge key, arrays have no identity contract and are not recursed into.
        return _array_union(nxt, base)

    def override_value(
        _config: Merger, path: list[object], _base: JsonValue, nxt: JsonValue
    ) -> JsonValue:
        # This handles scalars and same-type fallbacks. Enforce override validation.
        pointer = tuple(str(p) for p in path)
        strategy = overrides.get(pointer)
        if strategy is not None:
            # Will raise for invalid scalar+union.
            _strategy_for_path(overrides, pointer, nxt)
        return copy.deepcopy(nxt)

    def type_conflict(
        _config: Merger, path: list[object], _base: JsonValue, nxt: JsonValue
    ) -> JsonValue:
        pointer = tuple(str(p) for p in path)
        strategy = overrides.get(pointer)
        if strategy is not None:
            _strategy_for_path(overrides, pointer, nxt)
        # Base (nxt) always takes precedence on type conflicts.
        return copy.deepcopy(nxt)

    return Merger(
        [
            (dict, merge_dict),
            (list, merge_list),
        ],
        [override_value],
        [type_conflict],
    )


def _validate_document(value: JsonValue, *, name: str) -> None:
    """Validate that a value is a supported JSON-compatible document/value."""
    seen: set[int] = set()

    def walk(node: JsonValue, path: str) -> None:
        if _is_bool(node) or node is None or isinstance(node, str):
            return
        if isinstance(node, int) and not isinstance(node, bool):
            return
        if isinstance(node, float) and not isinstance(node, bool):
            if node != node or node in (float("inf"), float("-inf")):  # noqa: PLR0124
                raise ValueError(f"{name} contains non-finite number at {path or '<root>'}")
            return
        if isinstance(node, list):
            node_id = id(node)
            if node_id in seen:
                raise ValueError(f"{name} contains a cyclic structure at {path or '<root>'}")
            seen.add(node_id)
            for index, item in enumerate(node):
                walk(item, f"{path}/{index}" if path else f"/{index}")
            seen.remove(node_id)
            return
        if isinstance(node, dict):
            node_id = id(node)
            if node_id in seen:
                raise ValueError(f"{name} contains a cyclic structure at {path or '<root>'}")
            seen.add(node_id)
            for key, item in node.items():
                if not isinstance(key, str):
                    raise ValueError(
                        f"{name} contains a non-string mapping key at {path or '<root>'}: {key!r}"
                    )
                child = (
                    f"{path}/{key.replace('~', '~0').replace('/', '~1')}"
                    if path
                    else f"/{key.replace('~', '~0').replace('/', '~1')}"
                )
                walk(item, child)
            seen.remove(node_id)
            return
        kind = type(node).__name__
        raise ValueError(f"{name} contains unsupported value type at {path or '<root>'}: {kind}")

    walk(value, "")


def reconcile(
    base: JsonValue,
    projection: JsonValue,
    policy: MergePolicy | None = None,
) -> JsonValue:
    """Reconcile a projection document against a base document.

    The returned document is a new object and input documents are not mutated.
    """
    policy = policy or MergePolicy()
    overrides, merge_keys = policy.validated()

    _validate_document(base, name="Base")
    _validate_document(projection, name="Projection")
    _validate_overrides_against_base(overrides, base)
    _validate_merge_keys_against_base(merge_keys, base)

    # Work on copies so deepmerge or our strategies never mutate caller-owned inputs.
    base_copy = copy.deepcopy(base)
    projection_copy = copy.deepcopy(projection)

    # A root replace is authoritative for the whole document.
    root_strategy = overrides.get(())
    if root_strategy == "replace":
        return base_copy
    if root_strategy == "union" and _is_scalar(base_copy):
        raise ValueError(
            "Invalid strategy 'union' for scalar root value; scalars support only 'replace'"
        )

    merger = _make_merger(overrides, merge_keys)

    # For top-level scalar/base type conflict cases, enforce Base precedence directly.
    # (Merger also would via type_conflict override, but this keeps semantics explicit.)
    if type(base_copy) is not type(projection_copy) and not (
        _is_number(base_copy) and _is_number(projection_copy)
    ):
        # Different JSON types: Base wins. (bool/int handled by type check above)
        # But also handle dict/list/scalar mismatches.
        return base_copy

    # Same-type scalars: scalar default is replace.
    if _is_scalar(base_copy):
        # If root override was union, we already rejected it for scalars.
        return base_copy

    # Dict/list: delegate to merger.
    return merger.merge(projection_copy, base_copy)
