"""Insister: declarative configuration reconciler.

Public library API is intentionally small. The reconciliation engine can be used
without the CLI, controller, or filesystem layers.
"""

from __future__ import annotations

from insister.merge import MergePolicy, reconcile

__all__ = ["MergePolicy", "__version__", "reconcile"]

__version__ = "0.1.0"
