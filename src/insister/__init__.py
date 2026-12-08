"""Insister: declarative configuration reconciler.

Public library API is intentionally small. The reconciliation engine can be used
without the CLI, controller, or filesystem layers.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

from insister.merge import MergePolicy, reconcile

__all__ = ["MergePolicy", "__version__", "reconcile"]

try:
    __version__ = version("insister")
except PackageNotFoundError:  # pragma: no cover - source tree without installed metadata
    __version__ = "0.0.0"
