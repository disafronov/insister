"""Tests for the documented public Python API."""

from __future__ import annotations

from importlib.metadata import version

import insister


def test_public_api_exports() -> None:
    assert insister.__all__ == ["MergePolicy", "__version__", "reconcile"]


def test_version_matches_package_metadata() -> None:
    # The package version must have a single source of truth.
    assert insister.__version__ == version("insister")


def test_public_api_reconcile() -> None:
    result = insister.reconcile(
        {"managed": 1, "arr": [1]},
        {"managed": 9, "arr": [2], "user": True},
        insister.MergePolicy(),
    )
    assert result == {"managed": 1, "arr": [2, 1], "user": True}


def test_import_has_no_runtime_side_effects() -> None:
    # Importing the package must not import controller/watchdog/CLI modules.
    import subprocess  # noqa: PLC0415
    import sys  # noqa: PLC0415

    code = """
import sys
import insister
forbidden = ["insister.controller", "insister.cli", "watchdog"]
loaded = [name for name in forbidden if name in sys.modules]
print(",".join(loaded))
"""
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == ""
