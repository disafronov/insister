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
