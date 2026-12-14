"""Reconciliation engine.

This module implements the declarative reconciliation contract:

    Projection = Reconcile(Base, Projection, Policy)

It uses ``deepmerge`` as the merge engine for type dispatch/fallback handling,
while providing path-aware strategies for Base precedence and array union
semantics required by the Insister contract.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from deepmerge import Merger

from insister.jsonptr import parse_json_pointer, pointer_tokens_to_string

StrategyName = str
JsonValue = Any
MergeKeySpec = str | Sequence[str]


def _normalize_identity_spec(raw_path: str, raw_spec: object) -> tuple[str, ...]:
    """Normalize and validate one merge key value into identity components."""
    if isinstance(raw_spec, str):
        parts: tuple[str, ...] = (raw_spec,)
    elif isinstance(raw_spec, Sequence):
        parts = tuple(raw_spec)
    else:
        parts = ()
    if not parts or any(not isinstance(part, str) or not part for part in parts):
        raise ValueError(
            f"Invalid merge key {raw_spec!r} for path {raw_path!r}: must be a "
            "non-empty string or a sequence of non-empty strings"
        )
    for part in parts:
        if part.startswith("/"):
            try:
                parse_json_pointer(part)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid identity pointer {part!r} in merge key for path {raw_path!r}: {exc}"
                ) from exc
    return parts


@dataclass(frozen=True)
class MergePolicy:
    """Policy controlling merge strategy selection.

    ``overrides`` selects ``union``/``replace`` per JSON Pointer path.
    ``merge_keys`` selects identity-based array merging: the pointer must
    address an array of objects, and the value names the identity of an
    element. An identity is a field name, a JSON Pointer relative to the
    element, or a sequence combining several such components (for example
    ``{"/servers": "id", "/items": ["name", "namespace"]}``).

    Policy paths may contain the ``*`` wildcard token, which matches exactly
    one concrete path token (an array index or a mapping key) when the policy
    is applied or validated.
    """

    overrides: dict[str, StrategyName] = field(default_factory=dict)
    merge_keys: dict[str, MergeKeySpec] = field(default_factory=dict)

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

        # Reject overrides that can never take effect. Reachability accounts for
        # more specific exceptions, so a union override under a wildcard replace
        # parent stays valid.
        for child in normalized:
            if _is_reachable(normalized, child, competes_at_target=True):
                continue
            child_s = pointer_tokens_to_string(child)
            raise ValueError(
                f"Contradictory or unreachable override: {child_s!r} is always shadowed"
            )
        return normalized

    def normalized_merge_keys(self) -> dict[tuple[str, ...], tuple[str, ...]]:
        """Return validated identity specs keyed by JSON Pointer tokens."""
        normalized: dict[tuple[str, ...], tuple[str, ...]] = {}
        for raw_path, raw_spec in self.merge_keys.items():
            tokens = parse_json_pointer(raw_path)
            parts = _normalize_identity_spec(raw_path, raw_spec)
            if tokens in normalized:
                raise ValueError(f"Duplicate merge_keys entry for JSON Pointer {raw_path!r}")
            normalized[tokens] = parts
        return normalized

    def validated(
        self,
    ) -> tuple[dict[tuple[str, ...], StrategyName], dict[tuple[str, ...], tuple[str, ...]]]:
        """Return normalized overrides and merge keys after cross-validation."""
        overrides = self.normalized_overrides()
        merge_keys = self.normalized_merge_keys()
        _validate_pattern_ambiguity(overrides, what="override")
        _validate_pattern_ambiguity(merge_keys, what="merge_keys")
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


def _json_equal(left: JsonValue, right: JsonValue) -> bool:
    """Structural equality with bool/numeric distinction.

    Already-compared container pairs are memoized so shared subtrees (YAML
    aliases) are compared once per pair instead of once per occurrence.
    """
    return _json_equal_memo(left, right, set())


def _json_equal_memo(  # noqa: PLR0911
    left: JsonValue, right: JsonValue, equal_pairs: set[tuple[int, int]]
) -> bool:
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
        pair = (id(left), id(right))
        if pair in equal_pairs:
            return True
        equal = all(_json_equal_memo(a, b, equal_pairs) for a, b in zip(left, right, strict=True))
        if equal:
            equal_pairs.add(pair)
        return equal

    if isinstance(left, dict) and isinstance(right, dict):
        if left.keys() != right.keys():
            return False
        pair = (id(left), id(right))
        if pair in equal_pairs:
            return True
        equal = all(_json_equal_memo(left[key], right[key], equal_pairs) for key in left)
        if equal:
            equal_pairs.add(pair)
        return equal

    return False


def _freeze(value: JsonValue) -> tuple[object, ...]:
    """Return a hashable key consistent with :func:`_json_equal` semantics.

    Shared subtrees are frozen once per object so alias-heavy documents do not
    expand exponentially.
    """
    return _freeze_memo(value, {})


def _freeze_memo(value: JsonValue, memo: dict[int, tuple[object, ...]]) -> tuple[object, ...]:
    if value is None:
        return ("null",)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (int, float)):
        # bool is handled above; _json_equal compares int and float numerically.
        return ("number", value)
    if isinstance(value, str):
        return ("string", value)
    if isinstance(value, (list, dict)):
        identity = id(value)
        cached = memo.get(identity)
        if cached is not None:
            return cached
        if isinstance(value, list):
            frozen: tuple[object, ...] = (
                "array",
                tuple(_freeze_memo(item, memo) for item in value),
            )
        else:
            frozen = (
                "object",
                tuple(sorted((key, _freeze_memo(item, memo)) for key, item in value.items())),
            )
        memo[identity] = frozen
        return frozen
    raise TypeError(f"Unsupported value type: {type(value).__name__}")


def _pattern_matches(pattern: tuple[str, ...], path: tuple[str, ...]) -> bool:
    """Return True when a policy pattern matches a concrete path."""
    if len(pattern) != len(path):
        return False
    return all(pat in ("*", token) for pat, token in zip(pattern, path, strict=True))


def _literal_count(pattern: tuple[str, ...]) -> int:
    """Return the number of non-wildcard tokens in a pattern (its specificity)."""
    return sum(1 for token in pattern if token != "*")


def _patterns_overlap(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    """Return True when some concrete path could match both patterns."""
    if len(left) != len(right):
        return False
    return all(a in (b, "*") or b == "*" for a, b in zip(left, right, strict=True))


_WITNESS_BASE = "\u0000witness"
_MAX_REACHABILITY_CANDIDATES = 4096


def _representative(literals: set[str]) -> str:
    """Return a token distinct from every literal at a position."""
    token = _WITNESS_BASE
    while token in literals:
        token += "\u0000"
    return token


def _candidate_paths(
    target: tuple[str, ...], overrides: Mapping[tuple[str, ...], StrategyName]
) -> list[tuple[str, ...]] | None:
    """Instantiate a pattern's wildcards with representative concrete tokens.

    Tokens that appear literally in override patterns are enumerated; every
    other token behaves identically for pattern matching, so one representative
    distinct from those literals stands for them. Returns None when there are
    too many combinations.
    """
    choices: list[list[str]] = []
    total = 1
    for position, token in enumerate(target):
        if token != "*":
            choices.append([token])
            continue
        literals = {
            pattern[position]
            for pattern in overrides
            if position < len(pattern) and pattern[position] != "*"
        }
        options = sorted(literals | {_representative(literals)})
        choices.append(options)
        total *= len(options)
    if total > _MAX_REACHABILITY_CANDIDATES:
        return None
    paths: list[tuple[str, ...]] = [()]
    for option_list in choices:
        paths = [(*path, option) for path in paths for option in option_list]
    return paths


def _replace_covered(
    overrides: Mapping[tuple[str, ...], StrategyName],
    path: tuple[str, ...],
    *,
    at_target: bool,
) -> bool:
    """Return True when a replace strategy blocks ``path``.

    A replace strategy at any strict prefix prevents the walk from reaching the
    path. A merge key is also blocked by replace at the target itself.
    """
    depths = range(len(path) + 1) if at_target else range(len(path))
    return any(_lookup_policy(overrides, path[:depth]) == "replace" for depth in depths)


def _is_reachable(
    overrides: Mapping[tuple[str, ...], StrategyName],
    target: tuple[str, ...],
    *,
    competes_at_target: bool,
) -> bool:
    """Return True when some concrete path matching ``target`` can execute it.

    A rule is unreachable when every candidate path is blocked by a ``replace``
    strategy at a strict prefix (or at the target itself for merge keys).
    Overrides additionally compete by specificity at the target.
    """
    candidates = _candidate_paths(target, overrides)
    if candidates is None:
        return True  # cannot prove unreachability; stay permissive
    own = _literal_count(target)
    for concrete in candidates:
        if _replace_covered(overrides, concrete, at_target=not competes_at_target):
            continue
        if competes_at_target:
            best = max(
                (
                    _literal_count(pattern)
                    for pattern in overrides
                    if _pattern_matches(pattern, concrete)
                ),
                default=-1,
            )
            if own < best:
                continue
        return True
    return False


def _lookup_policy[ValueT](
    mapping: Mapping[tuple[str, ...], ValueT], path: tuple[str, ...]
) -> ValueT | None:
    """Resolve a concrete path against exact and wildcard policy patterns."""
    exact = mapping.get(path)
    if exact is not None:
        return exact
    best: ValueT | None = None
    best_score = -1
    for pattern, value in mapping.items():
        if _pattern_matches(pattern, path):
            score = _literal_count(pattern)
            if score > best_score:
                best = value
                best_score = score
    return best


def _validate_pattern_ambiguity(mapping: Mapping[tuple[str, ...], object], *, what: str) -> None:
    """Reject equally specific overlapping patterns with different values."""
    items = sorted(mapping.items())
    for index, (left, left_value) in enumerate(items):
        for right, right_value in items[index + 1 :]:
            if (
                _patterns_overlap(left, right)
                and _literal_count(left) == _literal_count(right)
                and left_value != right_value
            ):
                raise ValueError(
                    f"Ambiguous {what} patterns {pointer_tokens_to_string(left)!r} and "
                    f"{pointer_tokens_to_string(right)!r}: both match the same paths "
                    "with equal specificity but different values"
                )


def _structural_hash(value: JsonValue, memo: dict[int, int]) -> int:
    """Return a hash consistent with :func:`_json_equal`, memoizing subtrees.

    The digest is built from child digests, so a shared subtree is hashed once
    per distinct container instead of once per alias expansion.
    """
    if value is None:
        return hash(("null",))
    if isinstance(value, bool):
        return hash(("bool", value))
    if isinstance(value, (int, float)):
        # bool is handled above; equal int/float values have equal Python hashes.
        return hash(("number", value))
    if isinstance(value, str):
        return hash(("string", value))
    if isinstance(value, (list, dict)):
        identity = id(value)
        cached = memo.get(identity)
        if cached is not None:
            return cached
        if isinstance(value, list):
            digest = hash(("array", tuple(_structural_hash(item, memo) for item in value)))
        else:
            digest = hash(
                (
                    "object",
                    tuple(
                        sorted((key, _structural_hash(item, memo)) for key, item in value.items())
                    ),
                )
            )
        memo[identity] = digest
        return digest
    raise TypeError(f"Unsupported value type: {type(value).__name__}")


def _alias_unsafe_containers(root: JsonValue) -> set[int]:
    """Return ids of containers whose subtree contains an aliased container.

    A container is aliased when ``root`` reaches it through more than one path
    (for example a YAML anchor referenced twice). Retaining an aliased subtree
    at two output paths would couple them: mutating one occurrence would change
    the other. Retention sites therefore deep-copy elements whose subtree
    contains an alias, and this set answers that question in O(1).

    Aliasing propagates both ways: every descendant of an aliased container is
    reachable through the same multiple paths, and every ancestor of one would
    duplicate the alias if retained as a whole.
    """
    unsafe: set[int] = set()
    seen: set[int] = set()
    marked: set[int] = set()
    parents: dict[int, list[int]] = {}
    stack: list[JsonValue] = [root]
    while stack:
        node = stack.pop()
        if not isinstance(node, (dict, list)):
            continue
        node_id = id(node)
        if node_id in seen:
            # Second reach: mark the node and its descendants...
            pending: list[JsonValue] = [node]
            while pending:
                current = pending.pop()
                if not isinstance(current, (dict, list)) or id(current) in marked:
                    continue
                marked.add(id(current))
                unsafe.add(id(current))
                pending.extend(current.values() if isinstance(current, dict) else current)
            # ...then every ancestor, which would duplicate the alias.
            ancestors = list(parents.get(node_id, ()))
            while ancestors:
                current_id = ancestors.pop()
                if current_id in unsafe:
                    continue
                unsafe.add(current_id)
                ancestors.extend(parents.get(current_id, ()))
            continue
        seen.add(node_id)
        for child in node.values() if isinstance(node, dict) else node:
            if isinstance(child, (dict, list)):
                parents.setdefault(id(child), []).append(node_id)
                stack.append(child)
    return unsafe


def _array_union(
    base_list: list[JsonValue],
    projection_list: list[JsonValue],
    unsafe: set[int],
) -> list[JsonValue]:
    """Union arrays by keeping projection items and appending missing base items."""
    # Preserve existing projection elements (including duplicates) and order.
    # Elements carrying an alias are copied so no two output paths share one
    # occurrence; the memo keeps the sharing inside this union (as one deepcopy
    # of the list would) without expanding shared subtrees per occurrence.
    copied: dict[int, Any] = {}
    merged: list[JsonValue] = [
        copy.deepcopy(item, copied) if id(item) in unsafe else item for item in projection_list
    ]
    # Membership is hash-based, with memoized structural hashes and memoized
    # structural equality on collisions. Both memos are shared by the whole
    # union so shared subtrees (YAML aliases) are not expanded per occurrence.
    # Values are already validated as JSON-compatible by reconcile().
    hash_memo: dict[int, int] = {}
    equal_pairs: set[tuple[int, int]] = set()
    buckets: dict[int, list[JsonValue]] = {}
    for item in merged:
        buckets.setdefault(_structural_hash(item, hash_memo), []).append(item)
    for item in base_list:
        digest = _structural_hash(item, hash_memo)
        bucket = buckets.get(digest)
        if bucket is not None and any(
            _json_equal_memo(item, existing, equal_pairs) for existing in bucket
        ):
            continue
        merged.append(copy.deepcopy(item))
        buckets.setdefault(digest, []).append(item)
    return merged


def _identity_component(element: dict[str, JsonValue], part: str) -> tuple[bool, JsonValue]:
    """Resolve one identity component (field name or relative JSON Pointer)."""
    if part.startswith("/"):
        return _lookup_base_path(element, parse_json_pointer(part))
    if part in element:
        return True, element[part]
    return False, None


def _element_identity(element: JsonValue, spec: tuple[str, ...]) -> tuple[object, ...] | None:
    """Return the frozen identity of an element, or None when incomplete.

    Each identity component is either a field name or a JSON Pointer relative
    to the element. Components must resolve to scalars.
    """
    if not isinstance(element, dict):
        return None
    identity: list[object] = []
    for part in spec:
        found, value = _identity_component(element, part)
        if not found or not _is_scalar(value):
            return None
        identity.append(_freeze(value))
    return tuple(identity)


def _array_merge_by_key(
    config: Merger,
    path: list[object],
    projection_list: list[JsonValue],
    managed_list: list[JsonValue],
    spec: tuple[str, ...],
    *,
    unsafe: set[int],
) -> list[JsonValue]:
    """Union arrays of objects, matching managed elements by identity.

    Managed elements are matched to the first projection element carrying the
    same identity and merged recursively (managed fields win). Unmatched
    projection elements are preserved in place. Unmatched managed elements are
    appended in managed order. Duplicate projection elements are preserved.

    Recursive policy paths use the managed element's Base index, so index-based
    policy addresses Base positions regardless of Projection order.
    """
    merged = list(projection_list)
    positions: dict[tuple[object, ...], int] = {}
    for index, item in enumerate(merged):
        identity = _element_identity(item, spec)
        if identity is not None:
            positions.setdefault(identity, index)

    matched: set[int] = set()
    for managed_index, managed in enumerate(managed_list):
        identity = _element_identity(managed, spec)
        if identity is None:  # pragma: no cover - Base is validated before merging
            merged.append(copy.deepcopy(managed))
            continue
        target = positions.get(identity)
        if target is None:
            positions[identity] = len(merged)
            merged.append(copy.deepcopy(managed))
        else:
            matched.add(target)
            merged[target] = config.value_strategy(
                [*path, managed_index], merged[target], copy.deepcopy(managed)
            )
    # Unmatched projection elements stay shared; copy the ones carrying an
    # alias so no two output paths share one occurrence (memo as in the union).
    copied: dict[int, Any] = {}
    for index, item in enumerate(merged):
        if index not in matched and id(item) in unsafe:
            merged[index] = copy.deepcopy(item, copied)
    return merged


def _strategy_for_path(
    overrides: dict[tuple[str, ...], StrategyName],
    path: tuple[str, ...],
    base_value: JsonValue,
) -> StrategyName:
    """Resolve the effective strategy for a concrete path."""
    strategy = _lookup_policy(overrides, path)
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


def _array_index(token: str) -> int | None:
    """Parse a canonical RFC 6901 array index token.

    RFC 6901 array indices are ASCII decimal digits without leading zeroes
    (except ``0``). Non-ASCII digits are valid mapping keys, not indices.
    """
    if not token or any(char not in "0123456789" for char in token):
        return None
    if len(token) > 1 and token.startswith("0"):
        return None
    return int(token)


def _resolve_base_paths(
    base: JsonValue, pattern: tuple[str, ...]
) -> list[tuple[tuple[str, ...], JsonValue]]:
    """Expand a policy pattern against Base into concrete (path, value) matches.

    ``*`` expands to every mapping key or array index at that position.
    Explicit numeric tokens descend into arrays by Base index, so policy paths
    and their validation share one index contract.
    """
    matches: list[tuple[tuple[str, ...], JsonValue]] = [((), base)]
    for token in pattern:
        next_matches: list[tuple[tuple[str, ...], JsonValue]] = []
        for path, value in matches:
            if token == "*":
                if isinstance(value, dict):
                    for key, child in value.items():
                        next_matches.append(((*path, key), child))
                elif isinstance(value, list):
                    for index, child in enumerate(value):
                        next_matches.append(((*path, str(index)), child))
            elif isinstance(value, dict) and token in value:
                next_matches.append(((*path, token), value[token]))
            elif isinstance(value, list):
                position = _array_index(token)
                if position is not None and position < len(value):
                    next_matches.append(((*path, token), value[position]))
        matches = next_matches
        if not matches:
            break
    return matches


def _literal_prefix_present(base: JsonValue, pattern: tuple[str, ...]) -> bool:
    """Return True when the literal prefix before the first wildcard exists."""
    prefix: list[str] = []
    for token in pattern:
        if token == "*":
            break
        prefix.append(token)
    return bool(_resolve_base_paths(base, tuple(prefix)))


def _expand_token(value: JsonValue, token: str) -> tuple[list[JsonValue], bool]:
    """Expand one pattern token over a value.

    Returns the child values and whether a wildcard hit an empty container.
    """
    if token == "*":
        if isinstance(value, dict):
            return list(value.values()), not value
        if isinstance(value, list):
            return list(value), not value
        return [], False
    if isinstance(value, dict) and token in value:
        return [value[token]], False
    if isinstance(value, list):
        index = _array_index(token)
        if index is not None and index < len(value):
            return [value[index]], False
    return [], False


def _wildcard_expansion_is_vacuous(base: JsonValue, pattern: tuple[str, ...]) -> bool:
    """Return True when a pattern matched nothing only due to an empty container.

    Distinguishes a legitimate empty-container expansion (nothing to validate
    yet) from a path that cannot match anything, such as a typo or a scalar
    prefix. Only meaningful when the pattern has no matches.
    """
    frontier: list[JsonValue] = [base]
    for token in pattern:
        next_frontier: list[JsonValue] = []
        vacuous = False
        for value in frontier:
            children, empty = _expand_token(value, token)
            next_frontier.extend(children)
            vacuous = vacuous or empty
        if not next_frontier:
            return vacuous
        frontier = next_frontier
    return False


def _validate_overrides_against_base(
    overrides: dict[tuple[str, ...], StrategyName], base: JsonValue
) -> None:
    """Validate overrides against Base regardless of Projection contents."""
    for pattern in overrides:
        for concrete, value in _resolve_base_paths(base, pattern):
            # A replaced ancestor prevents the walk from reaching this path.
            if _replace_covered(overrides, concrete, at_target=False):
                continue
            _strategy_for_path(overrides, concrete, value)


def _validate_policy_consistency(
    overrides: dict[tuple[str, ...], StrategyName],
    merge_keys: dict[tuple[str, ...], tuple[str, ...]],
) -> None:
    """Reject merge_keys that can never take effect.

    A merge key is rejected only when every path it could address is governed
    by a replace strategy. Partially shadowed merge keys remain valid; they are
    validated and applied only at reachable paths.
    """
    for path in merge_keys:
        if _is_reachable(overrides, path, competes_at_target=False):
            continue
        raise ValueError(
            f"Contradictory merge_keys entry at {pointer_tokens_to_string(path)!r}: "
            "every matching path is covered by a replace override"
        )


def _base_element_identity(
    element: JsonValue, spec: tuple[str, ...], *, pointer: str, index: int
) -> tuple[object, ...]:
    """Validate one Base element against an identity spec and freeze it."""
    if not isinstance(element, dict):
        raise ValueError(
            f"merge_keys path {pointer!r}: Base array element {index} is not an object"
        )
    identity: list[object] = []
    for part in spec:
        found, component = _identity_component(element, part)
        if not found:
            if part.startswith("/"):
                raise ValueError(
                    f"merge_keys path {pointer!r}: Base array element {index} "
                    f"has no identity component at {part!r}"
                )
            raise ValueError(
                f"merge_keys path {pointer!r}: Base array element {index} has no {part!r} key"
            )
        if not _is_scalar(component):
            raise ValueError(
                f"merge_keys path {pointer!r}: Base array element {index} key "
                f"{part!r} must be a scalar"
            )
        identity.append(_freeze(component))
    return tuple(identity)


def _validate_merge_key_target(
    concrete: tuple[str, ...], value: JsonValue, spec: tuple[str, ...]
) -> None:
    """Validate one Base array against the effective identity spec."""
    concrete_pointer = pointer_tokens_to_string(concrete)
    if not isinstance(value, list):
        raise ValueError(f"merge_keys path {concrete_pointer!r} must reference an array in Base")
    identities: set[tuple[object, ...]] = set()
    for index, item in enumerate(value):
        frozen = _base_element_identity(item, spec, pointer=concrete_pointer, index=index)
        if frozen in identities:
            raise ValueError(
                f"merge_keys path {concrete_pointer!r}: duplicate identity in "
                f"Base array element {index}"
            )
        identities.add(frozen)


def _validate_merge_keys_against_base(
    merge_keys: dict[tuple[str, ...], tuple[str, ...]],
    overrides: dict[tuple[str, ...], StrategyName],
    base: JsonValue,
) -> None:
    """Validate effective merge keys against Base.

    Each concrete Base path is validated once with the merge key that runtime
    resolution would select (the most specific pattern). Paths governed by a
    more specific ``replace`` override are skipped because the merge key cannot
    run there. A wildcard pattern may legitimately match nothing when an
    expanded container is empty; otherwise it is an error.
    """
    resolved: dict[tuple[str, ...], JsonValue] = {
        concrete: value
        for pattern in merge_keys
        for concrete, value in _resolve_base_paths(base, pattern)
    }
    for concrete, value in resolved.items():
        if _replace_covered(overrides, concrete, at_target=True):
            continue
        spec = _lookup_policy(merge_keys, concrete)
        if spec is None:  # pragma: no cover - the path came from a merge_keys pattern
            continue
        _validate_merge_key_target(concrete, value, spec)

    for pattern in merge_keys:
        if _resolve_base_paths(base, pattern):
            continue
        pointer = pointer_tokens_to_string(pattern)
        if not _literal_prefix_present(base, pattern):
            raise ValueError(f"merge_keys path {pointer!r} is not present in Base")
        if _wildcard_expansion_is_vacuous(base, pattern):
            continue
        raise ValueError(f"merge_keys path {pointer!r} does not match any element in Base")


def _make_merger(
    overrides: dict[tuple[str, ...], StrategyName],
    merge_keys: dict[tuple[str, ...], tuple[str, ...]],
    projection: JsonValue,
) -> Merger:
    """Create a deepmerge Merger with path-aware strategies.

    deepmerge terminology: ``base`` is the existing Projection value and ``nxt``
    is the managed Base value (the overlay that wins). ``path`` is threaded
    through nested dictionaries, which lets both ``overrides`` and ``merge_keys``
    resolve their JSON Pointer target.

    ``projection`` is only inspected for aliasing when an array merge retains
    Projection elements for the first time, so documents without arrays never
    pay for the analysis.
    """
    unsafe_cache: set[int] | None = None

    def unsafe_containers() -> set[int]:
        nonlocal unsafe_cache
        if unsafe_cache is None:
            unsafe_cache = _alias_unsafe_containers(projection)
        return unsafe_cache

    def merge_dict(
        config: Merger, path: list[object], base: dict[str, JsonValue], nxt: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        # In deepmerge terms: base=projection(existing), nxt=base(managed).
        pointer = tuple(str(p) for p in path)
        strategy = _strategy_for_path(overrides, pointer, nxt)
        if strategy == "replace":
            return copy.deepcopy(nxt)

        # Union: preserve unmanaged keys from projection; enforce/merge keys from Base.
        # Keys that Base manages are merged below, so only unmanaged projection
        # values need their own copy. One memo per mapping keeps the sharing a
        # single deepcopy of the whole mapping would keep.
        result: dict[str, JsonValue] = {}
        copied: dict[int, Any] = {}
        for key, value in base.items():
            if key in nxt:
                result[key] = value
            else:
                result[key] = copy.deepcopy(value, copied)
        for key, nxt_value in nxt.items():
            child_path = [*path, key]
            if key not in result:
                result[key] = copy.deepcopy(nxt_value)
            else:
                # nxt_value is not copied here: every strategy that retains it
                # copies it at the retention site (replace, override, type
                # conflict, array append/merge), so an extra copy is redundant.
                result[key] = config.value_strategy(child_path, result[key], nxt_value)
        return result

    def merge_list(
        config: Merger, path: list[object], base: list[JsonValue], nxt: list[JsonValue]
    ) -> list[JsonValue]:
        # base=projection(existing), nxt=base(managed)
        pointer = tuple(str(p) for p in path)
        strategy = _strategy_for_path(overrides, pointer, nxt)
        if strategy == "replace":
            return copy.deepcopy(nxt)
        merge_key = _lookup_policy(merge_keys, pointer)
        if merge_key is not None:
            return _array_merge_by_key(
                config, path, base, nxt, merge_key, unsafe=unsafe_containers()
            )
        # Union: keep projection elements, append missing mandatory base elements.
        # Without a merge key, arrays have no identity contract and are not recursed into.
        return _array_union(nxt, base, unsafe_containers())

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
    """Validate that a value is a supported JSON-compatible document/value.

    YAML aliases parse into shared subtrees. ``active`` holds the containers on
    the current path and detects cycles; ``validated`` memoizes successfully
    validated containers so a shared acyclic subtree is walked once instead of
    once per occurrence. A validated container cannot participate in a cycle:
    its own walk would have reached every node that can reach it back.
    """
    active: set[int] = set()
    validated: set[int] = set()

    def walk(node: JsonValue, path: str) -> None:
        if _is_bool(node) or node is None or isinstance(node, str):
            return
        if isinstance(node, int) and not isinstance(node, bool):
            return
        if isinstance(node, float) and not isinstance(node, bool):
            if node != node or node in (float("inf"), float("-inf")):  # noqa: PLR0124
                raise ValueError(f"{name} contains non-finite number at {path or '<root>'}")
            return
        if isinstance(node, (list, dict)):
            node_id = id(node)
            if node_id in active:
                raise ValueError(f"{name} contains a cyclic structure at {path or '<root>'}")
            if node_id in validated:
                return
            active.add(node_id)
            if isinstance(node, list):
                for index, item in enumerate(node):
                    walk(item, f"{path}/{index}" if path else f"/{index}")
            else:
                for key, item in node.items():
                    if not isinstance(key, str):
                        raise ValueError(
                            f"{name} contains a non-string mapping key at "
                            f"{path or '<root>'}: {key!r}"
                        )
                    child = (
                        f"{path}/{key.replace('~', '~0').replace('/', '~1')}"
                        if path
                        else f"/{key.replace('~', '~0').replace('/', '~1')}"
                    )
                    walk(item, child)
            active.remove(node_id)
            validated.add(node_id)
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

    The returned document is independent from the inputs: it contains no
    caller-owned containers, so mutating it never mutates ``base`` or
    ``projection``. Internal sharing is not part of the contract: when the
    inputs share mutable subtrees (for example YAML anchors), the result may
    share them too, and mutating one occurrence can then affect another.
    Reconciliation does not introduce new sharing between subtrees that were
    independent in the inputs. Deep-copy a result subtree before mutating it
    when it must be isolated from other occurrences.
    """
    policy = policy or MergePolicy()
    overrides, merge_keys = policy.validated()

    _validate_document(base, name="Base")
    _validate_document(projection, name="Projection")
    _validate_overrides_against_base(overrides, base)
    _validate_merge_keys_against_base(merge_keys, overrides, base)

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

    merger = _make_merger(overrides, merge_keys, projection_copy)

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
