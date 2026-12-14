"""Tests for the reconciliation merge contract."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from typing import Any

import pytest

from insister.document import dumps_document, parse_document_text
from insister.merge import (
    MergePolicy,
    _freeze,
    _json_equal,
    _validate_document,
    reconcile,
)


def test_recursive_object_union_preserves_unmanaged() -> None:
    """Union merges managed properties and preserves unmanaged ones."""
    base = {"a": 1, "nested": {"x": 10}}
    projection = {"b": 2, "nested": {"y": 20}}

    result = reconcile(base, projection)

    assert result == {"a": 1, "b": 2, "nested": {"x": 10, "y": 20}}


def test_object_replace_makes_subtree_authoritative() -> None:
    """Replace on an object disallows additional properties."""
    base = {"managed": {"a": 1}}
    projection = {"managed": {"a": 999, "extra": "keep?"}, "other": True}
    policy = MergePolicy(overrides={"/managed": "replace"})

    result = reconcile(base, projection, policy)

    assert result == {"managed": {"a": 1}, "other": True}


def test_array_union_preserves_existing_and_appends_missing() -> None:
    """Array union keeps projection items and appends missing base items in base order."""
    base = {"items": [1, 2, 3]}
    projection = {"items": [3, 99, 1]}

    result = reconcile(base, projection)

    assert result == {"items": [3, 99, 1, 2]}


def test_array_union_does_not_reorder_existing() -> None:
    """Array union must not unnecessarily reorder existing projection elements."""
    base = {"items": ["a", "b", "c"]}
    projection = {"items": ["c", "a"]}

    result = reconcile(base, projection)

    assert result == {"items": ["c", "a", "b"]}


def test_array_union_restores_removed_mandatory_elements() -> None:
    """Mandatory elements removed from projection are restored."""
    base = {"items": [{"id": 1}, {"id": 2}]}
    projection = {"items": [{"id": 1}]}

    result = reconcile(base, projection)

    assert result == {"items": [{"id": 1}, {"id": 2}]}


def test_array_union_allows_additional_elements() -> None:
    """Projection may contain additional unmanaged array elements."""
    base = {"items": ["required"]}
    projection = {"items": ["user-added", "required", "another"]}

    result = reconcile(base, projection)

    assert result == {"items": ["user-added", "required", "another"]}


def test_array_union_does_not_introduce_duplicates() -> None:
    """Repeated reconciliation must not add duplicate mandatory elements."""
    base = {"items": [1, 2]}
    projection = {"items": [1, 2, 3]}

    once = reconcile(base, projection)
    twice = reconcile(base, once)

    assert once == {"items": [1, 2, 3]}
    assert twice == once


def test_array_union_preserves_existing_duplicates() -> None:
    """Existing duplicate elements in projection are preserved."""
    base = {"items": ["a"]}
    projection = {"items": ["a", "a", "b"]}

    result = reconcile(base, projection)

    assert result == {"items": ["a", "a", "b"]}


def test_array_replace_uses_exact_base_contents_and_order() -> None:
    """Replace on arrays makes the array exactly match Base."""
    base = {"ports": [80, 443]}
    projection = {"ports": [8080, 443, 80, 80]}
    policy = MergePolicy(overrides={"/ports": "replace"})

    result = reconcile(base, projection, policy)

    assert result == {"ports": [80, 443]}


def test_scalar_replace() -> None:
    """Scalar values are replaced by Base."""
    base = {"name": "base", "count": 2, "enabled": True, "gone": None}
    projection = {"name": "proj", "count": 99, "enabled": False, "gone": "nope"}

    result = reconcile(base, projection)

    assert result == base


def test_null_value_is_managed() -> None:
    """Null is a supported value and can be enforced."""
    base = {"value": None}
    projection = {"value": "something"}

    result = reconcile(base, projection)

    assert result == {"value": None}


def test_type_conflict_base_takes_precedence() -> None:
    """When types differ at the same location, Base wins."""
    base = {"node": {"a": 1}}
    projection = {"node": ["was", "a", "list"]}

    result = reconcile(base, projection)

    assert result == {"node": {"a": 1}}


def test_type_conflict_scalar_to_object() -> None:
    """Base object replaces projection scalar on type conflict."""
    base = {"node": "string"}
    projection = {"node": {"nested": True}}

    result = reconcile(base, projection)

    assert result == {"node": "string"}


def test_nested_overrides() -> None:
    """Nested path overrides apply to the targeted subtree only."""
    base = {
        "agents": {
            "entries": {
                "socrates": {
                    "tools": {"allow": ["read"]},
                    "config": {"temperature": 0},
                }
            }
        }
    }
    projection = {
        "agents": {
            "entries": {
                "socrates": {
                    "tools": {"allow": ["read", "write"], "deny": ["exec"]},
                    "config": {"temperature": 1, "top_p": 0.9},
                }
            }
        }
    }
    policy = MergePolicy(overrides={"/agents/entries/socrates/tools/allow": "replace"})

    result = reconcile(base, projection, policy)

    assert result == {
        "agents": {
            "entries": {
                "socrates": {
                    "tools": {"allow": ["read"], "deny": ["exec"]},
                    "config": {"temperature": 0, "top_p": 0.9},
                }
            }
        }
    }


def test_json_pointer_escaping() -> None:
    """JSON Pointer tokens escape ~ and / per RFC 6901."""
    base = {"a/b": {"c~d": 1}}
    projection = {"a/b": {"c~d": 2, "keep": True}}
    policy = MergePolicy(overrides={"/a~1b/c~0d": "replace"})

    result = reconcile(base, projection, policy)

    assert result == {"a/b": {"c~d": 1, "keep": True}}


def test_structural_equality_for_compound_array_elements() -> None:
    """Compound array elements are matched structurally."""
    base = {"items": [{"a": 1, "b": {"c": 2}}]}
    projection = {"items": [{"b": {"c": 2}, "a": 1}, {"extra": True}]}

    result = reconcile(base, projection)

    # Structurally equal element is already present; no duplicate added.
    assert result == {"items": [{"b": {"c": 2}, "a": 1}, {"extra": True}]}


def test_boolean_not_equal_to_numeric_in_arrays() -> None:
    """Booleans must not be treated as numeric values in array membership."""
    base = {"items": [True, False]}
    projection = {"items": [1, 0]}

    result = reconcile(base, projection)

    # 1 and 0 remain (unmanaged) and True/False are mandatory missing elements.
    assert result == {"items": [1, 0, True, False]}


def test_boolean_not_equal_to_numeric_true_false_variants() -> None:
    """No boolean/numeric conflation in either direction."""
    base = {"items": [1, 0]}
    projection = {"items": [True, False]}

    result = reconcile(base, projection)

    assert result == {"items": [True, False, 1, 0]}


def test_array_union_membership_matches_structural_equality() -> None:
    """Membership uses JSON equality: 1 == 1.0, but True != 1."""
    base = {"items": [True, 1, 1.0, {"a": [1]}, [1, {"b": 2}]]}
    projection = {"items": [1.0, {"a": [1]}, [1, {"b": 2}]]}

    result = reconcile(base, projection)

    assert result == {"items": [1.0, {"a": [1]}, [1, {"b": 2}], True]}


def test_array_union_with_nested_objects_and_arrays() -> None:
    """Nested compound elements use structural matching."""
    base = {"items": [[1, {"x": True}], {"k": [2, 3]}]}
    projection = {"items": [{"k": [2, 3]}]}

    result = reconcile(base, projection)

    assert result == {"items": [{"k": [2, 3]}, [1, {"x": True}]]}


def test_input_immutability() -> None:
    """Reconciliation must not mutate caller-owned input documents."""
    base = {"nested": {"a": 1}, "items": [1, {"x": 2}]}
    projection = {"nested": {"b": 2}, "items": [3], "extra": {"keep": True}}
    base_before = copy.deepcopy(base)
    projection_before = copy.deepcopy(projection)

    _ = reconcile(base, projection)

    assert base == base_before
    assert projection == projection_before


def test_reconciliation_idempotence() -> None:
    """Applying reconciliation twice yields the same result."""
    base = {"a": 1, "arr": [1, 2], "nested": {"x": True}}
    projection = {"a": 9, "arr": [2, 99], "nested": {"x": False, "y": "ok"}, "user": 1}
    policy = MergePolicy(overrides={"/arr": "union"})

    once = reconcile(base, projection, policy)
    twice = reconcile(base, once, policy)

    assert twice == once


def test_ownership_transition_as_specified() -> None:
    """Ownership lifecycle follows the contract."""
    # 1. An unmanaged value exists in Projection.
    projection = {"feature": {"enabled": False, "mode": "local"}}
    base_empty: dict[str, object] = {}

    step1 = reconcile(base_empty, projection)
    assert step1 == {"feature": {"enabled": False, "mode": "local"}}

    # 2. The value is added to Base.
    base_owned = {"feature": {"enabled": True}}
    # 3. Projection becomes declaratively managed.
    step3 = reconcile(base_owned, step1)
    assert step3 == {"feature": {"enabled": True, "mode": "local"}}

    # 4. The value is removed from Base.
    step4 = reconcile(base_empty, step3)
    # 5. The current value remains in Projection.
    assert step4 == {"feature": {"enabled": True, "mode": "local"}}

    # 6. The application can subsequently modify or remove it.
    app_modified = {"feature": {"enabled": False, "mode": "local"}}
    step6 = reconcile(base_empty, app_modified)
    assert step6 == {"feature": {"enabled": False, "mode": "local"}}

    app_removed = {"feature": {"mode": "local"}}
    step6b = reconcile(base_empty, app_removed)
    assert step6b == {"feature": {"mode": "local"}}


def test_value_originated_exclusively_in_base() -> None:
    """Values introduced by Base remain after Base release (but are now unmanaged)."""
    base = {"injected": {"flag": True}}
    projection: dict[str, object] = {}

    managed = reconcile(base, projection)
    assert managed == {"injected": {"flag": True}}

    released = reconcile({}, managed)
    assert released == {"injected": {"flag": True}}

    # Now unmanaged: app can remove it.
    removed = reconcile({}, {"other": 1})
    assert removed == {"other": 1}


def test_replace_on_scalar_value() -> None:
    """Scalar replace is the only supported scalar strategy."""
    base = {"v": 42}
    projection = {"v": "old"}
    policy = MergePolicy(overrides={"/v": "replace"})

    result = reconcile(base, projection, policy)

    assert result == {"v": 42}


def test_union_on_scalar_is_rejected() -> None:
    """Scalars do not support union."""
    base = {"v": 1}
    projection = {"v": 2}
    policy = MergePolicy(overrides={"/v": "union"})

    with pytest.raises(ValueError, match=r"scalar|union"):
        reconcile(base, projection, policy)


def test_unknown_strategy_is_rejected() -> None:
    """Invalid strategy names are rejected."""
    base = {"v": 1}
    projection = {"v": 2}
    policy = MergePolicy(overrides={"/v": "merge"})

    with pytest.raises(ValueError, match=r"strategy|merge"):
        reconcile(base, projection, policy)


def test_invalid_json_pointer_is_rejected() -> None:
    """Invalid JSON Pointer paths are rejected."""
    base = {"v": 1}
    projection = {"v": 2}
    policy = MergePolicy(overrides={"not-a-pointer": "replace"})

    with pytest.raises(ValueError, match=r"JSON Pointer|pointer"):
        reconcile(base, projection, policy)


def test_contradictory_nested_override_under_replace_is_rejected() -> None:
    """An override under a replaced parent is unreachable/contradictory."""
    base = {"a": {"b": [1]}}
    projection = {"a": {"b": [2]}}
    policy = MergePolicy(overrides={"/a": "replace", "/a/b": "union"})

    with pytest.raises(ValueError, match=r"contradict|unreachable|replace"):
        reconcile(base, projection, policy)


def test_root_replace_makes_whole_document_authoritative() -> None:
    """Root replace means the whole projection is Base."""
    base = {"a": 1}
    projection = {"a": 2, "extra": True}
    policy = MergePolicy(overrides={"": "replace"})

    result = reconcile(base, projection, policy)

    assert result == {"a": 1}


def test_empty_base_preserves_projection() -> None:
    """An empty base releases nothing and preserves existing projection."""
    result = reconcile({}, {"keep": {"nested": [1, 2]}})
    assert result == {"keep": {"nested": [1, 2]}}


def test_empty_projection_is_filled_from_base() -> None:
    """Missing/empty projection values are filled from base."""
    result = reconcile({"a": 1, "b": [2]}, {})
    assert result == {"a": 1, "b": [2]}


def test_deeply_nested_type_conflict() -> None:
    """Type conflict deep in the tree is resolved in favor of Base."""
    base = {"a": {"b": {"c": [1]}}}
    projection = {"a": {"b": {"c": {"was": "object"}}}}

    result = reconcile(base, projection)

    assert result == {"a": {"b": {"c": [1]}}}


def test_array_union_structural_equal_nested_object_not_duplicated() -> None:
    """Structurally equal nested objects are not appended again."""
    base = {"items": [{"k": [1, 2], "m": {"x": True}}]}
    projection = {"items": [{"m": {"x": True}, "k": [1, 2]}]}

    result = reconcile(base, projection)

    assert result == {"items": [{"m": {"x": True}, "k": [1, 2]}]}


def test_merge_key_updates_matched_element_in_place() -> None:
    """merge_keys matches array elements by identity and updates them in place."""
    base = {"servers": [{"id": 1, "port": 80, "tls": False}]}
    projection = {
        "servers": [
            {"id": 1, "port": 9999, "note": "user-added"},
            {"id": 2, "port": 8080},
        ]
    }
    policy = MergePolicy(merge_keys={"/servers": "id"})

    result = reconcile(base, projection, policy)

    assert result == {
        "servers": [
            {"id": 1, "port": 80, "tls": False, "note": "user-added"},
            {"id": 2, "port": 8080},
        ]
    }


def test_merge_key_does_not_duplicate_updated_element() -> None:
    """The motivating bug: updating a managed element must not append a duplicate."""
    base = {"servers": [{"id": 1, "port": 80}]}
    projection = {"servers": [{"id": 1, "port": 9999}]}
    policy = MergePolicy(merge_keys={"/servers": "id"})

    result = reconcile(base, projection, policy)

    assert result == {"servers": [{"id": 1, "port": 80}]}


def test_merge_key_appends_missing_and_preserves_order() -> None:
    """Unmatched managed elements are appended; projection order is preserved."""
    base = {"servers": [{"id": 1, "name": "a"}, {"id": 3, "name": "c"}]}
    projection = {"servers": [{"id": 3, "name": "c-user"}, {"id": 2, "name": "b"}]}
    policy = MergePolicy(merge_keys={"/servers": "id"})

    result = reconcile(base, projection, policy)

    assert result == {
        "servers": [
            {"id": 3, "name": "c"},
            {"id": 2, "name": "b"},
            {"id": 1, "name": "a"},
        ]
    }


def test_merge_key_preserves_elements_without_key() -> None:
    """Projection elements lacking the identity key are left untouched."""
    base = {"servers": [{"id": 1, "port": 80}]}
    projection = {"servers": [{"name": "legacy"}, {"id": 1, "port": 9999}]}
    policy = MergePolicy(merge_keys={"/servers": "id"})

    result = reconcile(base, projection, policy)

    assert result == {"servers": [{"name": "legacy"}, {"id": 1, "port": 80}]}


def test_merge_key_duplicate_projection_identities_preserved() -> None:
    """Duplicate keyed projection elements are preserved; the first is updated."""
    base = {"servers": [{"id": 1, "port": 80}]}
    projection = {"servers": [{"id": 1, "port": 1}, {"id": 1, "port": 2}]}
    policy = MergePolicy(merge_keys={"/servers": "id"})

    result = reconcile(base, projection, policy)

    assert result == {"servers": [{"id": 1, "port": 80}, {"id": 1, "port": 2}]}


def test_merge_key_nested_pointer() -> None:
    """merge_keys resolves nested JSON Pointer paths."""
    base = {"app": {"servers": [{"name": "a", "port": 80}]}}
    projection = {"app": {"servers": [{"name": "a", "port": 1}]}}
    policy = MergePolicy(merge_keys={"/app/servers": "name"})

    result = reconcile(base, projection, policy)

    assert result == {"app": {"servers": [{"name": "a", "port": 80}]}}


@pytest.mark.parametrize(
    ("base", "path", "key", "match"),
    [
        ({"other": []}, "/servers", "id", "not present"),
        ({"servers": {}}, "/servers", "id", "must reference an array"),
        ({"servers": [1]}, "/servers", "id", "not an object"),
        ({"servers": [{"name": "a"}]}, "/servers", "id", "has no 'id' key"),
        ({"servers": [{"id": [1]}]}, "/servers", "id", "must be a scalar"),
    ],
)
def test_merge_key_validation_rejects_invalid_base(
    base: dict[str, object], path: str, key: str, match: str
) -> None:
    """Invalid merge_keys targets are rejected against the Base document."""
    with pytest.raises(ValueError, match=match):
        reconcile(base, {}, MergePolicy(merge_keys={path: key}))


def test_merge_key_under_replace_override_rejected() -> None:
    """A merge_keys target covered by a replace override can never run."""
    policy = MergePolicy(
        overrides={"/servers": "replace"},
        merge_keys={"/servers/detail": "id"},
    )
    with pytest.raises(ValueError, match="replace override"):
        reconcile({"servers": {}}, {}, policy)


def test_merge_key_rejects_empty_key() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        MergePolicy(merge_keys={"/servers": ""}).normalized_merge_keys()


def test_merge_key_nested_identity_pointer() -> None:
    """Identity may be addressed by a JSON Pointer relative to the element."""
    base = {"items": [{"metadata": {"name": "a"}, "v": 1}]}
    projection = {
        "items": [
            {"metadata": {"name": "a"}, "v": 2},
            {"metadata": {"name": "b"}, "v": 3},
        ]
    }
    policy = MergePolicy(merge_keys={"/items": "/metadata/name"})

    result = reconcile(base, projection, policy)

    assert result == {
        "items": [
            {"metadata": {"name": "a"}, "v": 1},
            {"metadata": {"name": "b"}, "v": 3},
        ]
    }


def test_merge_key_composite_identity() -> None:
    """A list identity matches by the combination of all components."""
    base = {
        "items": [
            {"name": "a", "ns": "x", "v": 1},
            {"name": "a", "ns": "y", "v": 2},
        ]
    }
    projection = {
        "items": [
            {"name": "a", "ns": "y", "v": 9},
            {"name": "a", "ns": "x", "v": 8},
        ]
    }
    policy = MergePolicy(merge_keys={"/items": ["name", "ns"]})

    result = reconcile(base, projection, policy)

    assert result == {
        "items": [
            {"name": "a", "ns": "y", "v": 2},
            {"name": "a", "ns": "x", "v": 1},
        ]
    }


def test_merge_key_composite_mixes_field_and_pointer() -> None:
    """Composite identity components may mix field names and pointers."""
    base = {"items": [{"metadata": {"ns": "x"}, "name": "a", "v": 1}]}
    projection = {"items": [{"metadata": {"ns": "x"}, "name": "a", "v": 2}]}
    policy = MergePolicy(merge_keys={"/items": ["/metadata/ns", "name"]})

    result = reconcile(base, projection, policy)

    assert result == {"items": [{"metadata": {"ns": "x"}, "name": "a", "v": 1}]}


def test_merge_key_projection_element_missing_identity_component_untouched() -> None:
    """Projection elements lacking any identity component are left untouched."""
    base = {"items": [{"metadata": {"name": "a"}, "v": 1}]}
    projection = {"items": [{"metadata": {}, "v": 2}]}
    policy = MergePolicy(merge_keys={"/items": "/metadata/name"})

    result = reconcile(base, projection, policy)

    assert result == {
        "items": [
            {"metadata": {}, "v": 2},
            {"metadata": {"name": "a"}, "v": 1},
        ]
    }


def test_merge_key_duplicate_identity_in_base_rejected() -> None:
    """Ambiguous declarative ownership (duplicate identity in Base) is rejected."""
    base = {"servers": [{"id": 1, "p": 1}, {"id": 1, "p": 2}]}

    with pytest.raises(ValueError, match="duplicate identity"):
        reconcile(base, {}, MergePolicy(merge_keys={"/servers": "id"}))


def test_wildcard_merge_key_for_nested_array() -> None:
    """A wildcard lets merge_keys address arrays nested in array elements."""
    base = {"servers": [{"id": 1, "disks": [{"dev": "sda", "size": 10}]}]}
    projection = {
        "servers": [
            {
                "id": 1,
                "disks": [{"dev": "sda", "size": 999}, {"dev": "sdb", "size": 5}],
            }
        ]
    }
    policy = MergePolicy(merge_keys={"/servers": "id", "/servers/*/disks": "dev"})

    result = reconcile(base, projection, policy)

    assert result == {
        "servers": [
            {
                "id": 1,
                "disks": [{"dev": "sda", "size": 10}, {"dev": "sdb", "size": 5}],
            }
        ]
    }


def test_wildcard_merge_key_matches_mapping_keys() -> None:
    """A wildcard also matches single mapping keys, not only array indices."""
    base = {"apps": {"web": {"servers": [{"id": 1, "port": 80}]}}}
    projection = {"apps": {"web": {"servers": [{"id": 1, "port": 9999}]}}}
    policy = MergePolicy(merge_keys={"/apps/*/servers": "id"})

    result = reconcile(base, projection, policy)

    assert result == {"apps": {"web": {"servers": [{"id": 1, "port": 80}]}}}


def test_wildcard_override_inside_array_element() -> None:
    """A wildcard override applies to fields of identity-matched elements."""
    base = {"servers": [{"id": 1, "tags": ["a"]}]}
    projection = {"servers": [{"id": 1, "tags": ["b", "c"]}]}
    policy = MergePolicy(
        merge_keys={"/servers": "id"},
        overrides={"/servers/*/tags": "replace"},
    )

    result = reconcile(base, projection, policy)

    assert result == {"servers": [{"id": 1, "tags": ["a"]}]}


def test_wildcard_override_matches_mapping_keys() -> None:
    """A wildcard override applies to every matching mapping entry."""
    base = {"agents": {"a": {"allow": ["read"]}, "b": {"allow": ["write"]}}}
    projection = {"agents": {"a": {"allow": ["read", "exec"]}, "b": {"allow": ["write", "exec"]}}}
    policy = MergePolicy(overrides={"/agents/*/allow": "replace"})

    result = reconcile(base, projection, policy)

    assert result == {"agents": {"a": {"allow": ["read"]}, "b": {"allow": ["write"]}}}


def test_wildcard_merge_key_validated_against_every_matched_element() -> None:
    """Every Base element matched by the wildcard must satisfy the merge key."""
    base = {"servers": [{"id": 1, "disks": [{"dev": "sda"}]}, {"id": 2, "disks": [{"size": 1}]}]}
    policy = MergePolicy(merge_keys={"/servers": "id", "/servers/*/disks": "dev"})

    with pytest.raises(ValueError, match=r"has no 'dev' key"):
        reconcile(base, {}, policy)


def test_wildcard_merge_key_with_empty_base_array_is_allowed() -> None:
    """An empty Base array makes the wildcard match nothing; the policy stays valid."""
    policy = MergePolicy(merge_keys={"/servers": "id", "/servers/*/disks": "dev"})

    result = reconcile({"servers": []}, {}, policy)

    assert result == {"servers": []}


def test_wildcard_merge_key_without_base_prefix_rejected() -> None:
    """A wildcard path whose literal prefix is absent from Base is rejected."""
    with pytest.raises(ValueError, match="not present in Base"):
        reconcile({}, {}, MergePolicy(merge_keys={"/servers/*/disks": "dev"}))


def test_exact_override_wins_over_wildcard() -> None:
    """The most specific override (fewest wildcards) is applied."""
    base = {"servers": [{"id": 1, "tags": ["a"]}, {"id": 2, "tags": ["x"]}]}
    projection = {"servers": [{"id": 1, "tags": ["b"]}, {"id": 2, "tags": ["y"]}]}
    policy = MergePolicy(
        merge_keys={"/servers": "id"},
        overrides={"/servers/*/tags": "replace", "/servers/0/tags": "union"},
    )

    result = reconcile(base, projection, policy)

    assert result == {
        "servers": [
            {"id": 1, "tags": ["b", "a"]},
            {"id": 2, "tags": ["x"]},
        ]
    }


def test_ambiguous_wildcard_overrides_rejected() -> None:
    """Equally specific overlapping wildcard overrides are ambiguous."""
    policy = MergePolicy(overrides={"/a/*": "union", "/*/b": "replace"})

    with pytest.raises(ValueError, match="Ambiguous"):
        policy.validated()


def test_wildcard_replace_makes_nested_override_unreachable() -> None:
    """An override nested under a guaranteed replace subtree is unreachable."""
    policy = MergePolicy(overrides={"/servers/*": "replace", "/servers/*/tags": "union"})

    with pytest.raises(ValueError, match=r"contradict|unreachable|replace"):
        policy.validated()


def test_merge_key_under_wildcard_replace_rejected() -> None:
    """A merge key entirely covered by a replace override can never run."""
    policy = MergePolicy(
        overrides={"/servers/*/disks": "replace"},
        merge_keys={"/servers/*/disks": "dev"},
    )

    with pytest.raises(ValueError, match="replace override"):
        policy.validated()


def test_numeric_policy_path_refers_to_base_position_with_reordered_projection() -> None:
    """Exact index paths address Base positions, independent of Projection order."""
    base = {"servers": [{"id": 1, "tags": ["a"]}, {"id": 2, "tags": ["b"]}]}
    projection = {
        "servers": [
            {"id": 99, "tags": ["unmanaged"]},
            {"id": 2, "tags": ["y"]},
            {"id": 1, "tags": ["x"]},
        ]
    }
    policy = MergePolicy(
        merge_keys={"/servers": "id"},
        overrides={"/servers/*/tags": "replace", "/servers/0/tags": "union"},
    )

    result = reconcile(base, projection, policy)

    assert result == {
        "servers": [
            {"id": 99, "tags": ["unmanaged"]},
            {"id": 2, "tags": ["b"]},
            {"id": 1, "tags": ["x", "a"]},
        ]
    }


def test_numeric_policy_path_is_validated_against_base_array_element() -> None:
    """Numeric index paths are resolved against Base during validation."""
    base = {"servers": [{"id": 1, "port": 80}]}
    policy = MergePolicy(merge_keys={"/servers": "id"}, overrides={"/servers/0/port": "union"})

    with pytest.raises(ValueError, match="scalar"):
        reconcile(base, {}, policy)


def test_shadowed_wildcard_merge_key_is_not_validated() -> None:
    """Each Base path is validated with the effective (most specific) merge key."""
    base = {
        "apps": {
            "special": {"servers": [{"name": "only-name", "port": 1}]},
            "web": {"servers": [{"id": 7, "port": 2}]},
        }
    }
    projection = {
        "apps": {
            "special": {"servers": [{"name": "only-name", "port": 9}]},
            "web": {"servers": [{"id": 7, "port": 9}]},
        }
    }
    policy = MergePolicy(merge_keys={"/apps/*/servers": "id", "/apps/special/servers": "name"})

    result = reconcile(base, projection, policy)

    assert result == base


def test_merge_key_shadowed_by_more_specific_replace_override_not_validated() -> None:
    """A merge key that cannot run at a Base path is not validated there."""
    base = {"apps": {"special": {"servers": [{"name": "x"}]}}}
    policy = MergePolicy(
        merge_keys={"/apps/*/servers": "id"},
        overrides={"/apps/special/servers": "replace"},
    )

    result = reconcile(base, {}, policy)

    assert result == base


def test_wildcard_merge_key_with_non_empty_unmatched_prefix_rejected() -> None:
    """A wildcard path matching nothing in a non-empty Base is rejected."""
    base = {"servers": [{"id": 1, "disks": [{"dev": "sda"}]}]}
    policy = MergePolicy(merge_keys={"/servers": "id", "/servers/*/diks": "dev"})

    with pytest.raises(ValueError, match="match"):
        reconcile(base, {}, policy)


def test_wildcard_merge_key_with_scalar_prefix_rejected() -> None:
    """A wildcard path through a scalar prefix cannot match and is rejected."""
    policy = MergePolicy(merge_keys={"/servers/*/disks": "dev"})

    with pytest.raises(ValueError, match="match"):
        reconcile({"servers": 5}, {}, policy)


def test_wildcard_merge_key_with_empty_mapping_container_allowed() -> None:
    """An empty mapping at a wildcard position is a legitimate vacuous expansion."""
    policy = MergePolicy(merge_keys={"/apps/*/servers": "id"})

    result = reconcile({"apps": {}}, {}, policy)

    assert result == {"apps": {}}


def test_wildcard_merge_key_allows_optional_field_in_some_elements() -> None:
    """Elements without the optional field are skipped; present ones are merged."""
    base = {"servers": [{"id": 1, "disks": [{"dev": "sda", "size": 10}]}, {"id": 2}]}
    projection = {
        "servers": [
            {"id": 1, "disks": [{"dev": "sda", "size": 99}]},
            {"id": 2, "note": "no disks"},
        ]
    }
    policy = MergePolicy(merge_keys={"/servers": "id", "/servers/*/disks": "dev"})

    result = reconcile(base, projection, policy)

    assert result == {
        "servers": [
            {"id": 1, "disks": [{"dev": "sda", "size": 10}]},
            {"id": 2, "note": "no disks"},
        ]
    }


def test_more_specific_union_parent_exception_keeps_merge_key_reachable() -> None:
    """A more specific union exception prevents a false unreachable rejection."""
    base = {"apps": {"special": {"servers": [{"id": 1, "port": 1}]}}}
    projection = {"apps": {"special": {"servers": [{"id": 1, "port": 9}]}}}
    policy = MergePolicy(
        overrides={"/apps/*": "replace", "/apps/special": "union"},
        merge_keys={"/apps/special/servers": "id"},
    )

    result = reconcile(base, projection, policy)

    assert result == base


def test_more_specific_union_parent_exception_keeps_nested_override_reachable() -> None:
    """A more specific union exception prevents a false unreachable rejection."""
    policy = MergePolicy(
        overrides={
            "/apps/*": "replace",
            "/apps/special": "union",
            "/apps/special/tools": "replace",
        }
    )

    policy.validated()  # must not raise


def test_distinct_equal_length_merge_key_shadowed_by_replace_rejected() -> None:
    """A merge key wholly covered by a distinct replace pattern is rejected."""
    policy = MergePolicy(
        overrides={"/apps/*/servers": "replace"},
        merge_keys={"/apps/special/servers": "id"},
    )

    with pytest.raises(ValueError, match="replace"):
        policy.validated()


def test_partially_shadowed_merge_key_allowed_with_existing_projection_element() -> None:
    """A partially shadowed merge key stays valid; replace wins where effective."""
    base = {"apps": {"special": {"servers": [{"name": "x", "port": 1}]}}}
    projection = {"apps": {"special": {"servers": [{"name": "x", "port": 9}]}}}
    policy = MergePolicy(
        merge_keys={"/apps/*/servers": "id"},
        overrides={"/apps/special/servers": "replace"},
    )

    result = reconcile(base, projection, policy)

    assert result == base


def test_canonical_array_index_is_resolved_against_base() -> None:
    """Canonical ASCII index tokens descend into Base arrays during validation."""
    base = {"arr": [{"v": 1}]}
    policy = MergePolicy(overrides={"/arr/0/v": "union"})

    with pytest.raises(ValueError, match="scalar"):
        reconcile(base, {}, policy)


@pytest.mark.parametrize("token", ["01", "\u0661", "\u00b2"])
def test_noncanonical_index_tokens_do_not_address_array_elements(token: str) -> None:
    """RFC 6901 indices are ASCII without leading zeroes; others are mapping keys only."""
    base = {"arr": [{"v": 1}, {"v": 2}]}
    policy = MergePolicy(overrides={f"/arr/{token}/v": "union"})

    result = reconcile(base, {}, policy)

    assert result == base


def test_unicode_mapping_key_is_preserved() -> None:
    """A non-ASCII token is still a valid mapping key."""
    base = {"arr": {"\u0661": {"v": 1}}}
    policy = MergePolicy(overrides={"/arr/\u0661/v": "union"})

    with pytest.raises(ValueError, match="scalar"):
        reconcile(base, {}, policy)


def test_root_replace_makes_descendant_override_unreachable() -> None:
    """The empty pointer is a strict prefix and must be checked for replace."""
    with pytest.raises(ValueError, match="unreachable"):
        MergePolicy(overrides={"": "replace", "/x": "union"}).validated()


def test_root_replace_makes_nested_merge_key_unreachable() -> None:
    """A root replace blocks every merge key below it."""
    with pytest.raises(ValueError, match="replace"):
        MergePolicy(overrides={"": "replace"}, merge_keys={"/x": "id"}).validated()


def test_root_replace_makes_root_merge_key_unreachable() -> None:
    """A merge key at the root is blocked by a root replace override."""
    with pytest.raises(ValueError, match="replace"):
        MergePolicy(overrides={"": "replace"}, merge_keys={"": "id"}).validated()


def test_root_replace_override_is_itself_reachable() -> None:
    """The root override itself must not be rejected as unreachable."""
    MergePolicy(overrides={"": "replace"}).validated()


def test_merge_key_not_validated_under_replaced_ancestor() -> None:
    """A merge key under a replaced ancestor is skipped during Base validation."""
    base = {
        "apps": {
            "special": {"servers": [{"name": "x"}]},
            "web": {"servers": [{"id": 1}]},
        }
    }
    projection = {
        "apps": {
            "special": {"servers": [{"name": "old"}]},
            "web": {"servers": [{"id": 1, "extra": True}]},
        }
    }
    policy = MergePolicy(
        overrides={"/apps/special": "replace"},
        merge_keys={"/apps/*/servers": "id"},
    )

    result = reconcile(base, projection, policy)

    assert result == {
        "apps": {
            "special": {"servers": [{"name": "x"}]},
            "web": {"servers": [{"id": 1, "extra": True}]},
        }
    }


def test_wildcard_override_not_validated_under_replaced_ancestor() -> None:
    """A wildcard override under a replaced ancestor is skipped during validation."""
    base = {"apps": {"special": {"tags": 1}, "web": {"tags": ["ok"]}}}
    projection = {"apps": {"special": {"tags": 9}, "web": {"tags": ["x"]}}}
    policy = MergePolicy(overrides={"/apps/special": "replace", "/apps/*/tags": "union"})

    result = reconcile(base, projection, policy)

    assert result == {"apps": {"special": {"tags": 1}, "web": {"tags": ["x", "ok"]}}}


def test_witness_token_does_not_collide_with_user_literal() -> None:
    """A wildcard representative must differ from every literal at its position."""
    policy = MergePolicy(
        overrides={"/a/\u0000witness": "replace"},
        merge_keys={"/a/*": "id"},
    )

    policy.validated()  # /a/other is reachable; must not raise


class _CountingList(list[object]):
    """List that counts how many times it is iterated."""

    visits = 0

    def __iter__(self) -> Iterator[object]:
        type(self).visits += 1
        return super().__iter__()


class _CountingStr(str):
    """String that counts equality comparisons and hashing."""

    comparisons = 0
    hashes = 0

    def __eq__(self, other: object) -> bool:
        type(self).comparisons += 1
        return super().__eq__(other)

    def __hash__(self) -> int:
        type(self).hashes += 1
        return super().__hash__()


def _shared_chain(depth: int, leaf: object) -> object:
    """Return a list graph where every level references its child twice."""
    node = leaf
    for _ in range(depth):
        node = [node, node]
    return node


def test_validate_document_walks_shared_subtrees_once() -> None:
    """Successful subtree validation is memoized instead of repeated per alias."""
    _CountingList.visits = 0
    leaf = _CountingList([1])

    _validate_document(_shared_chain(20, leaf), name="document")

    # Without memoization the shared leaf is walked 2**20 times.
    assert _CountingList.visits == 1


def test_validate_document_still_rejects_cycles_in_shared_graphs() -> None:
    """Cycle detection must survive memoization of successful subtrees."""
    shared: list[object] = [1]
    cyclic: list[object] = [shared, shared]
    shared.append(cyclic)

    with pytest.raises(ValueError, match="cyclic"):
        _validate_document(cyclic, name="document")


def test_freeze_walks_shared_subtrees_once() -> None:
    """Freezing memoizes shared descendants instead of expanding every alias."""
    _CountingList.visits = 0
    leaf = _CountingList([1])

    frozen = _freeze(_shared_chain(20, leaf))

    # Without memoization the shared leaf is frozen 2**20 times.
    assert _CountingList.visits == 1
    assert frozen[0] == "array"


def test_json_equal_walks_shared_subtrees_once() -> None:
    """Structural equality memoizes already-compared shared subtree pairs."""
    _CountingStr.comparisons = 0
    depth = 20
    left = _shared_chain(depth, _CountingStr("leaf"))
    right = _shared_chain(depth, _CountingStr("leaf"))

    assert _json_equal(left, right)

    # Without memoization the leaves are compared 2**depth times. With it, only
    # the leaf pair is compared, once per element of the first list level.
    assert _CountingStr.comparisons == 2


def test_array_union_shared_graphs_hash_and_compare_once_per_pair() -> None:
    """Array union memoizes shared-subtree hashing and structural equality."""
    _CountingStr.hashes = 0
    _CountingStr.comparisons = 0
    depth = 16
    base = {"items": [_shared_chain(depth, _CountingStr("leaf"))]}
    projection = {"items": [_shared_chain(depth, _CountingStr("leaf"))]}

    result = reconcile(base, projection)

    assert len(result["items"]) == 1
    # Without memoization hashing and equality expand the shared graph 2**depth
    # times; with it every distinct node pair is visited once.
    assert _CountingStr.hashes <= 16
    assert _CountingStr.comparisons == 2


def test_array_union_shared_graphs_with_different_leaves_stay_distinct() -> None:
    """Structurally different shared graphs are not conflated by their shape."""
    depth = 5
    base = {"items": [_shared_chain(depth, "base-leaf")]}
    projection = {"items": [_shared_chain(depth, "projection-leaf")]}

    result = reconcile(base, projection)

    assert len(result["items"]) == 2
    assert result["items"][0] == _shared_chain(depth, "projection-leaf")
    assert result["items"][1] == _shared_chain(depth, "base-leaf")


def test_array_union_hash_collisions_fall_back_to_structural_equality(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hash collision must not merge structurally distinct values."""
    monkeypatch.setattr("insister.merge._structural_hash", lambda value, memo: 0)
    base = {"items": [True, 1, 1.0, {"a": [1]}]}
    projection = {"items": [1.0, {"a": [1]}]}

    result = reconcile(base, projection)

    assert result == {"items": [1.0, {"a": [1]}, True]}


def test_reconcile_shared_yaml_subtrees_leaves_inputs_untouched() -> None:
    """Reconciling aliased documents neither mutates inputs nor unmanaged values."""
    base = parse_document_text(
        "shared: &s {managed: 1}\nfirst: *s\nsecond: *s\n", fmt="yaml", source="base"
    )
    projection = parse_document_text(
        "shared: &s {unmanaged: 2}\nfirst: *s\nextra: *s\n", fmt="yaml", source="projection"
    )
    base_before = copy.deepcopy(base)
    projection_before = copy.deepcopy(projection)

    result = reconcile(base, projection)

    assert base == base_before
    assert projection == projection_before
    assert result == {
        "shared": {"unmanaged": 2, "managed": 1},
        "first": {"unmanaged": 2, "managed": 1},
        "second": {"managed": 1},
        "extra": {"unmanaged": 2},
    }


def test_reconciled_document_above_legacy_limit_round_trips() -> None:
    """A reconciled document larger than the removed limit must be readable again."""
    base = {"items": list(range(50_001))}
    projection = {"items": list(range(50_001, 100_002))}

    result = reconcile(base, projection)
    text = dumps_document(result, fmt="yaml")

    assert parse_document_text(text, fmt="yaml", source="round-trip") == result


def _element_by_id(items: list[object], element_id: int) -> dict[str, Any]:
    """Return the first mapping element with the given ``id``."""
    for item in items:
        assert isinstance(item, dict)
        if item.get("id") == element_id:
            return item
    raise AssertionError(f"no element with id {element_id}")


def test_replace_targets_sharing_base_subtree_are_independent() -> None:
    """Two replace targets fed by one Base subtree must not alias in the result."""
    shared = {"x": {"y": 1}}
    base = {"a": shared, "b": shared}
    projection = {"a": {"keep": 1}, "b": {"keep": 2}}
    policy = MergePolicy(overrides={"/a": "replace", "/b": "replace"})

    result = reconcile(base, projection, policy)

    assert isinstance(result, dict)
    result["a"]["x"]["y"] = 99
    assert result["b"]["x"]["y"] == 1


def test_union_does_not_alias_paths_merged_from_one_base_subtree() -> None:
    """Union at two paths over one shared Base subtree keeps them independent."""
    shared = {"x": {"y": 1}, "s": "v"}
    base = {"a": shared, "b": shared}
    projection = {"a": {"u": 1}, "b": {"u": 2}}

    result = reconcile(base, projection)

    assert isinstance(result, dict)
    result["a"]["x"]["y"] = 99
    assert result["b"]["x"]["y"] == 1


def test_new_key_does_not_alias_a_merged_path_from_one_base_subtree() -> None:
    """A Base subtree inserted as a new key stays independent from a merged path."""
    shared = {"x": {"y": 1}}
    base = {"a": shared, "b": shared}
    projection = {"a": {"u": 1}}

    result = reconcile(base, projection)

    assert isinstance(result, dict)
    result["a"]["x"]["y"] = 99
    assert result["b"]["x"]["y"] == 1


def test_unmanaged_path_does_not_alias_a_merged_path_from_projection_alias() -> None:
    """A merged key aliased with an unmanaged key must not couple their output."""
    shared = {"x": {"y": 1}}
    base = {"a": {"managed": 1}}
    projection = {"a": shared, "extra": shared}

    result = reconcile(base, projection)

    assert isinstance(result, dict)
    result["a"]["x"]["y"] = 99
    assert result["extra"]["x"]["y"] == 1


def test_array_union_does_not_alias_shared_managed_elements() -> None:
    """Elements appended by array union are independent across paths."""
    shared = [{"id": 1, "v": {"n": 1}}, {"id": 2, "v": {"n": 2}}]
    base = {"a": shared, "b": shared}
    projection = {"a": [{"id": 9}], "b": [{"id": 8}]}

    result = reconcile(base, projection)

    assert isinstance(result, dict)
    first = _element_by_id(result["a"], 1)
    second = _element_by_id(result["b"], 1)
    first["v"]["n"] = 99
    assert second["v"]["n"] == 1


def test_yaml_alias_managed_and_unmanaged_paths_stay_independent() -> None:
    """An alias shared by a managed and an unmanaged path must not couple output."""
    base = parse_document_text("managed: {x: 1}\n", fmt="yaml", source="base")
    projection = parse_document_text(
        "managed: &s {user: {n: 1}}\nunmanaged: *s\n", fmt="yaml", source="projection"
    )

    result = reconcile(base, projection)

    assert isinstance(result, dict)
    result["managed"]["user"]["n"] = 99
    assert result["unmanaged"]["user"]["n"] == 1

    # YAML keeps sharing through anchors, so the same must hold after a round-trip.
    reloaded = parse_document_text(dumps_document(result, fmt="yaml"), fmt="yaml", source="reload")
    reloaded["managed"]["user"]["n"] = 98
    assert reloaded["unmanaged"]["user"]["n"] == 1


def test_mutating_result_does_not_touch_inputs() -> None:
    """The result is independent from caller-owned inputs in the mutation direction."""
    base = {"nested": {"a": 1}, "items": [{"x": 1}]}
    projection = {"nested": {"b": 2}, "items": [{"y": 2}], "extra": {"k": True}}
    base_before = copy.deepcopy(base)
    projection_before = copy.deepcopy(projection)

    result = reconcile(base, projection)

    assert isinstance(result, dict)
    result["nested"]["a"] = 99
    result["items"][0]["y"] = 99
    result["extra"]["k"] = False
    assert base == base_before
    assert projection == projection_before


def test_deep_reconcile_is_idempotent_and_preserves_inputs() -> None:
    """A deep single-child chain exercises the recursive merge without copying bases."""
    depth = 200
    base: object = {"leaf": {"n": 1}}
    projection: object = {"leaf": {"n": 0, "user": 1}}
    for index in range(depth):
        base = {f"level{index}": base}
        projection = {f"level{index}": projection}
    base_before = copy.deepcopy(base)
    projection_before = copy.deepcopy(projection)

    result = reconcile(base, projection)

    assert result == reconcile(base, result)
    assert base == base_before
    assert projection == projection_before


def test_array_union_does_not_alias_one_projection_element_retained_twice() -> None:
    """One aliased Projection element retained at two paths stays independent."""
    shared = {"x": 1}
    base: dict[str, Any] = {"a": {"items": []}, "b": {"items": []}}
    projection = {"a": {"items": [shared]}, "b": {"items": [shared]}}

    result = reconcile(base, projection)

    assert isinstance(result, dict)
    first = result["a"]["items"][0]
    second = result["b"]["items"][0]
    assert first is not second
    first["x"] = 99
    assert second["x"] == 1


def test_merge_key_does_not_alias_unmatched_projection_elements() -> None:
    """Unmatched Projection elements retained by a merge key stay independent."""
    shared = {"x": 1}
    base: dict[str, Any] = {"a": {"items": []}, "b": {"items": []}}
    projection = {"a": {"items": [shared]}, "b": {"items": [shared]}}
    policy = MergePolicy(merge_keys={"/a/items": "id", "/b/items": "id"})

    result = reconcile(base, projection, policy)

    assert isinstance(result, dict)
    first = result["a"]["items"][0]
    second = result["b"]["items"][0]
    assert first is not second
    first["x"] = 99
    assert second["x"] == 1


def test_array_union_does_not_alias_nested_projection_alias() -> None:
    """An alias nested inside two retained elements stays independent."""
    shared = {"x": 1}
    base: dict[str, Any] = {"a": {"items": []}, "b": {"items": []}}
    projection = {"a": {"items": [{"inner": shared}]}, "b": {"items": [{"inner": shared}]}}

    result = reconcile(base, projection)

    assert isinstance(result, dict)
    result["a"]["items"][0]["inner"]["x"] = 99
    assert result["b"]["items"][0]["inner"]["x"] == 1
