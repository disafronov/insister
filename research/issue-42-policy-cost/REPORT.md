## Summary

I measured the policy-validation pipeline on `origin/main` (`304199a`, v1.2.5, Python 3.12.16). For the policies Insister ships and documents (1-6 entries), `validated()` costs tens of microseconds and is not worth changing. Cost becomes material only for policies with hundreds of entries: `validated()` grows quadratically (0.5 ms at 17 entries, 672 ms at 647), and for a small document it can be 56-81% of `reconcile()`. On large documents the dominant cost is not the static policy work at all, but the linear `_lookup_policy` scans inside Base validation and the merge walk.

Recommendation: **no production change now**. If large policies are a supported use case, the minimal controller-side preparation is safe and removes the static share (1.5-56% of `reconcile()` depending on document size), but it should be a separately authorized change. Do not cache on `MergePolicy` itself.

## Static vs. Base-dependent work

Static (depends only on the policy; result can be reused as long as the policy contents are unchanged):

- `MergePolicy.validated()` (`merge.py:108`): JSON Pointer parsing, strategy/identity normalization, duplicate checks, `_validate_pattern_ambiguity` for overrides and merge keys, per-pattern `_is_reachable(...)` (representative candidate paths), and `_validate_policy_consistency` for merge keys.

Base-dependent (must be repeated when Base changes):

- `_validate_overrides_against_base(overrides, base)` (`merge.py:634`) - expands every override pattern over Base via `_resolve_base_paths` and checks strategy/type compatibility per concrete path.
- `_validate_merge_keys_against_base(merge_keys, overrides, base)` (`merge.py:712`) - expands merge-key patterns over Base, validates identities per concrete array, and re-expands patterns that matched nothing to distinguish an empty container from a typo.

Both run on every `reconcile()` call (`merge.py:895-896`), i.e. on startup, on every watched file event, and every `reconcile_interval_seconds` (default 5 s) per document. Note that `config._parse_policy` already calls `validated()` once at load time and discards the result (`config.py:157`).

## Measurements

All numbers are medians of repeated runs; full reproduction script at the end.

**A. Static `validated()` vs. policy size** (document 20 services x 10 servers x 5 disks):

| policy entries | `validated()` |
|---:|---:|
| 17 | 0.49 ms |
| 27 | 1.42 ms |
| 47 | 4.70 ms |
| 87 | 14.15 ms |
| 167 | 46.44 ms |
| 327 | 167.08 ms |
| 647 | 671.63 ms |

Doubling the policy size multiplies the cost by ~4: quadratic.

**B. Phase breakdown** (document 100 x 20 x 8 = 64,728 nodes, policy 209 entries):

| phase | time |
|---|---:|
| `validated()` (static) | 70.65 ms |
| `_validate_overrides_against_base` | 2,091.59 ms |
| `_validate_merge_keys_against_base` | 185.20 ms |
| `reconcile()` end-to-end | 5,208.64 ms |

**C. Static share of `reconcile()` vs. document size** (policy 209 entries):

| document | `validated()` | `reconcile()` | share |
|---|---:|---:|---:|
| 10 x 5 x 3 | 72.53 ms | 129.72 ms | 55.9% |
| 40 x 10 x 5 | 63.70 ms | 651.26 ms | 9.8% |
| 100 x 20 x 8 | 78.69 ms | 5,131.93 ms | 1.5% |

**D. Typical README-style policy** (2 overrides, 2 merge keys): `validated()` 0.03 ms, `reconcile()` 0.41 ms.

Additional observations:

- The representative-path bound behaves as documented: a crafted policy with a candidate product of 4096 spends 3 ms in `validated()`; at 6561 the product exceeds `_MAX_REACHABILITY_CANDIDATES` and `_candidate_paths` returns `None` immediately (4 ms), i.e. the check is conservatively skipped.
- Profiling `validated()` at 327 patterns attributes ~87% of the time to `normalized_overrides` -> `_is_reachable`, mainly `_replace_covered` -> `_lookup_policy` -> `_pattern_matches` (linear scans), and ~12% to `_validate_pattern_ambiguity`.
- For comparison, an exact `_json_equal` of the 64,728-node Base costs ~36 ms, which is what an exact-equality reuse of Base-dependent work would have to pay.

## Complexity

With `P` policy patterns, depth `D`, `C` representative candidates (capped at 4096), `N` Base nodes and `K` matched concrete paths:

- `normalized_overrides`: O(P) parsing plus per-pattern reachability. `_candidate_paths` gathers literals by scanning all patterns for every wildcard position: O(P^2 * D) overall. Each candidate pays `_replace_covered` (O(D) prefix lookups, each `_lookup_policy` O(P * D)) and the specificity `max` O(P * D): worst case O(P * C * D^2 * P), bounded by C.
- `_validate_pattern_ambiguity`: O(P^2 * D).
- `_validate_overrides_against_base`: O(K * P * D^2) - this is why it is the largest measured phase on large documents.
- `_validate_merge_keys_against_base`: O(K * M * D) for effective-spec lookup plus O(elements * spec) identity validation, with up to three Base expansions per unmatched pattern.
- Merge walk (not validation, but it shares the primitive): `_lookup_policy` per mapping/array node, O(N * P * D).

The cap bounds the representative-path enumeration, but not the O(P^2 * D) literal gathering, nor the per-candidate scans.

## Demonstrated correctness / maintenance issues

- Wildcard policies landed in `d083032` (v1.2.0) and were followed by three fix commits: `ef19c35`, `143a0ac`, `a6e9631` (143, 141 and 141 changed lines in `merge.py`, plus tests and README). They fixed, among other things, Base-index consistency for recursive paths, effective merge key vs. every matching pattern, semantic (not raw-overlap) reachability, root replace, witness/literal collisions, and canonical array indexes. Issue #16 documents the validation/runtime mismatches that motivated them.
- Reachability is inherently a bounded approximation: the documented contract already says rules are conservatively accepted when the representative space is too large. That is a deliberate correctness/complexity trade-off, not a defect, but it means the analysis can never be both exact and cheap in the worst case.
- I found no current correctness defect: 225 tests pass on `origin/main`.

## Options

**0. No change.** For representative policies (examples ship 1-2 overrides, no merge keys), `validated()` is 0.03 ms. All measured costs above come from synthetic policies with 200-650 entries. Keeping the current design avoids new API surface and preserves mutation semantics exactly.

**1. Controller prepares the static normalized policy.** Compute `policy.validated()` once in the controller and pass `(overrides, merge_keys)` into an internal reconcile entry point; `reconcile()` keeps its public behavior. To avoid changing `MergePolicy` mutation semantics, invalidate by exact content (`policy.overrides != snapshot`, `policy.merge_keys != snapshot`, O(P)), never by object identity. No stale-cache risk; no Base dependence.
- Payoff: removes the static share, i.e. 1.5% (large document) to 55.9% (small document, 209 entries), up to ~81% for a 647-entry policy on a small document.
- Cost/risk: low; roughly 30-50 lines plus a private function. For representative policies it saves < 1 ms.

**2. Reuse Base-dependent validation while Base content is unchanged.** The controller loads Base on every reconcile; compare it with the previously validated Base via `_json_equal` (exact, ~36 ms on the 64,728-node doc) and skip both Base-dependent phases when equal. Key it on (Base content, prepared policy content). This is a cache, but with exact value invalidation, not a stale one.
- Payoff: up to ~44% of `reconcile()` on large documents (40% overrides + 4% merge keys), less on small ones.
- Cost/risk: moderate; retains the previous Base in memory, touches the retry path, and is outside the "static normalized policy" scope. It also does not help when Base actually changes - which is the case the issue says must repeat.

**3. Index `_lookup_policy`.** Group patterns by length (and optionally first literal / trie) while preserving "most specific matching pattern wins" exactly. This is the shared primitive behind the merge walk, both Base-dependent phases and reachability; it is the only option that attacks the dominant costs (B: ~90% of `reconcile()`).
- Payoff: potentially large (the large-document scenario is almost entirely repeated linear scans).
- Cost/risk: highest; subtle specificity semantics, needs its own tests and separate authorization.

**4. Micro-optimize reachability.** `_replace_covered` scans all patterns even when the policy contains no `replace` strategy at all; `_candidate_paths` recomputes per-position literal sets for every target. Both are contained changes (a precomputed replace-prefix set / per-position literal cache).
- Payoff: at 327 patterns, `_replace_covered`-related scans are ~54% of `validated()` in the profile.
- Cost/risk: low, but it only reduces the static part.

## Recommendation

1. Keep the current public design and do not cache on `MergePolicy`; the frozen dataclass holds mutable dicts and `validated()` must keep observing their current contents.
2. For today's representative policies, costs are negligible - no change.
3. If policies with hundreds of entries are an expected use case, Option 1 is the minimal safe step: it removes the static share without touching specificity, ambiguity, partial shadowing, Base index or empty-container behavior (the same normalized structures and the same validation functions are reused).
4. Option 3 is the only measured change that addresses the dominant large-document costs; it deserves its own issue if that scenario matters. Option 2 is safe but should be decided separately because it is a cache and retains Base in memory.

## Limitations

Synthetic documents, single machine (Python 3.12.16), medians over 3-5 runs; run-to-run variance on the largest scenario is roughly +/-25%, so absolute numbers should be read as orders of magnitude. Measurements were taken at `origin/main` (`304199a`); the policy-validation functions were also verified identical on the other checkout used for the first pass, so the numbers are not specific to one branch.

<details>
<summary>Reproduction script (<code>issue42_repro.py</code>, run with <code>PYTHONPATH=src .venv/bin/python issue42_repro.py</code>)</summary>

```python
"""Issue #42 reproduction: MergePolicy validation cost.

Run from the repository root:

    PYTHONPATH=src .venv/bin/python issue42_repro.py

Numbers are medians of repeated runs on origin/main (304199a).
"""

from __future__ import annotations

import json
import statistics
import time
from collections.abc import Callable
from typing import Any

from insister.merge import (
    MergePolicy,
    _validate_merge_keys_against_base,
    _validate_overrides_against_base,
    reconcile,
)


def timeit(fn: Callable[[], Any], repeat: int = 5) -> float:
    samples = []
    for _ in range(repeat):
        start = time.perf_counter()
        fn()
        samples.append(time.perf_counter() - start)
    return statistics.median(samples)


def make_doc(services: int, servers: int, disks: int) -> dict[str, Any]:
    return {
        "global": {"feature_flags": {f"f{i}": i % 2 == 0 for i in range(20)}},
        "services": [
            {
                "name": f"svc{i}",
                "tags": ["prod"],
                "servers": [
                    {
                        "id": f"s{j}",
                        "labels": {f"l{k}": "v" for k in range(3)},
                        "disks": [{"dev": f"d{k}", "size": 1} for k in range(disks)],
                    }
                    for j in range(servers)
                ],
            }
            for i in range(services)
        ],
    }


def make_policy(scale: int) -> MergePolicy:
    overrides = {
        "/logging": "replace",
        "/services/*/tags": "replace",
        "/services/*/servers/*/labels/l0": "replace",
        "/services/*/servers/*/labels/l1": "replace",
    }
    merge_keys = {
        "/services": "name",
        "/services/*/servers": "id",
        "/services/*/servers/*/disks": "dev",
    }
    for k in range(scale):
        overrides[f"/services/*/servers/*/labels/x{k}"] = "union"
        overrides[f"/services/*/servers/*/disks/*/attr{k}"] = "union"
    return MergePolicy(overrides=overrides, merge_keys=merge_keys)


def ms(seconds: float) -> str:
    return f"{seconds * 1000:9.2f} ms"


def main() -> None:
    print("A. static validated() vs policy size (doc 20x10x5)")
    for scale in (5, 10, 20, 40, 80, 160, 320):
        policy = make_policy(scale)
        entries = len(policy.overrides) + len(policy.merge_keys)
        print(f"  {entries:4d} entries  validated() {ms(timeit(policy.validated))}")

    print()
    print("B. phase breakdown (doc 100x20x8, policy 209 entries)")
    policy = make_policy(100)
    base = make_doc(100, 20, 8)
    projection = json.loads(json.dumps(base))
    overrides, merge_keys = policy.validated()
    print(f"  validated()               {ms(timeit(policy.validated))}")
    print(f"  overrides_vs_base         {ms(timeit(lambda: _validate_overrides_against_base(overrides, base)))}")
    print(f"  merge_keys_vs_base        {ms(timeit(lambda: _validate_merge_keys_against_base(merge_keys, overrides, base)))}")
    print(f"  reconcile() end-to-end    {ms(timeit(lambda: reconcile(base, projection, policy), repeat=3))}")

    print()
    print("C. static share of reconcile vs document size (policy 209 entries)")
    for services, servers, disks in ((10, 5, 3), (40, 10, 5), (100, 20, 8)):
        doc = make_doc(services, servers, disks)
        proj = json.loads(json.dumps(doc))
        validated = timeit(policy.validated)
        end_to_end = timeit(lambda: reconcile(doc, proj, policy), repeat=3)
        print(
            f"  doc {services:3d}x{servers:2d}x{disks}: validated() {ms(validated)} "
            f"reconcile {ms(end_to_end)} ({validated / end_to_end * 100:5.1f}%)"
        )

    print()
    print("D. typical README-style policy (4 entries)")
    typical = MergePolicy(
        overrides={"/servers/*/tags": "replace"},
        merge_keys={"/servers": "id", "/servers/*/disks": "dev"},
    )
    small = {
        "servers": [
            {"id": f"s{i}", "tags": ["a"], "disks": [{"dev": "d0", "size": 10}]}
            for i in range(5)
        ]
    }
    print(
        f"  validated() {ms(timeit(typical.validated))} "
        f"reconcile {ms(timeit(lambda: reconcile(small, json.loads(json.dumps(small)), typical)))}"
    )


if __name__ == "__main__":
    main()
```

</details>
