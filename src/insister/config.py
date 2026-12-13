"""Controller configuration loading and validation."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from insister.jsonptr import parse_json_pointer
from insister.merge import MergeKeySpec, MergePolicy


class ConfigError(ValueError):
    """Raised when controller configuration is invalid."""


@dataclass(frozen=True)
class WatchConfig:
    """Filesystem watch and reconciliation timing settings."""

    debounce_ms: int = 100
    reconcile_interval_seconds: float = 5.0


@dataclass(frozen=True)
class DocumentConfig:
    """Configuration for one Base/Projection document pair."""

    name: str
    base: Path
    projection: Path
    policy: MergePolicy = field(default_factory=MergePolicy)


@dataclass(frozen=True)
class InsisterConfig:
    """Top-level Insister controller configuration."""

    documents: tuple[DocumentConfig, ...]
    watch: WatchConfig = WatchConfig()


def _configured_path(value: str) -> Path:
    """Build the filesystem path exactly as configured.

    ``..`` must not be collapsed lexically: POSIX resolves symlinks before
    applying ``..``, so ``link/../file`` can select a different file than the
    lexically normalized path. Symlinks are intentionally preserved because
    Kubernetes ConfigMap mounts expose files through versioned symlink targets
    that change on update.
    """
    return Path(value)


def _path_identity(path: Path) -> Path:
    """Return the symlink-resolved identity of a configured path.

    Identity is used only for static conflict validation at startup. It never
    replaces the configured path used for filesystem access, so dynamic
    Kubernetes symlinks keep working. Filesystem changes after startup can
    invalidate this check; runtime conflicts are outside its scope.
    """
    try:
        return Path(os.path.realpath(path))
    except OSError:
        return Path(os.path.abspath(path))


def _expect_mapping(value: Any, *, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"{context} must be a mapping")
    for key in value:
        if not isinstance(key, str):
            raise ConfigError(f"{context} keys must be strings")
    return value


def _reject_unknown_keys(mapping: dict[str, Any], *, allowed: set[str], context: str) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise ConfigError(f"Unknown option(s) in {context}: {', '.join(unknown)}")


def _parse_watch(value: Any) -> WatchConfig:
    if value is None:
        return WatchConfig()
    mapping = _expect_mapping(value, context="watch")
    _reject_unknown_keys(
        mapping,
        allowed={"debounce_ms", "reconcile_interval_seconds"},
        context="watch",
    )
    debounce_ms = mapping.get("debounce_ms", 100)
    interval = mapping.get("reconcile_interval_seconds", 5.0)

    if not isinstance(debounce_ms, int) or isinstance(debounce_ms, bool) or debounce_ms < 0:
        raise ConfigError("watch.debounce_ms must be a non-negative integer")
    if not isinstance(interval, (int, float)) or isinstance(interval, bool) or interval <= 0:
        raise ConfigError("watch.reconcile_interval_seconds must be a positive number")

    return WatchConfig(debounce_ms=debounce_ms, reconcile_interval_seconds=float(interval))


def _parse_policy(value: Any, *, context: str) -> MergePolicy:
    if value is None:
        return MergePolicy()
    mapping = _expect_mapping(value, context=context)
    _reject_unknown_keys(mapping, allowed={"overrides", "merge_keys"}, context=context)
    overrides_raw = mapping.get("overrides", {})
    overrides_mapping = _expect_mapping(overrides_raw, context=f"{context}.overrides")

    overrides: dict[str, str] = {}
    for raw_path, strategy in overrides_mapping.items():
        if not isinstance(strategy, str):
            raise ConfigError(f"Override strategy for {raw_path!r} in {context} must be a string")
        # Validate path eagerly.
        try:
            parse_json_pointer(raw_path)
        except ValueError as exc:
            raise ConfigError(f"Invalid JSON Pointer in {context}.overrides: {raw_path!r}") from exc
        if strategy not in {"union", "replace"}:
            raise ConfigError(
                f"Invalid strategy {strategy!r} for {raw_path!r} in {context}.overrides; "
                "supported strategies are 'union' and 'replace'"
            )
        overrides[raw_path] = strategy

    merge_keys_raw = mapping.get("merge_keys", {})
    merge_keys_mapping = _expect_mapping(merge_keys_raw, context=f"{context}.merge_keys")

    merge_keys: dict[str, MergeKeySpec] = {}
    for raw_path, raw_key in merge_keys_mapping.items():
        try:
            parse_json_pointer(raw_path)
        except ValueError as exc:
            raise ConfigError(
                f"Invalid JSON Pointer in {context}.merge_keys: {raw_path!r}"
            ) from exc
        if isinstance(raw_key, str) and raw_key:
            merge_keys[raw_path] = raw_key
        elif (
            isinstance(raw_key, list)
            and raw_key
            and all(isinstance(part, str) and part for part in raw_key)
        ):
            merge_keys[raw_path] = tuple(raw_key)
        else:
            raise ConfigError(
                f"Merge key for {raw_path!r} in {context}.merge_keys must be a non-empty "
                "string or a non-empty list of non-empty strings"
            )

    policy = MergePolicy(overrides=overrides, merge_keys=merge_keys)
    try:
        # Validate strategy names, paths, and override/merge_keys contradictions.
        policy.validated()
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc

    return policy


def _parse_document(value: Any, *, index: int) -> DocumentConfig:
    context = f"documents[{index}]"
    mapping = _expect_mapping(value, context=context)
    _reject_unknown_keys(
        mapping,
        allowed={"name", "base", "projection", "policy"},
        context=context,
    )

    name = mapping.get("name")
    base = mapping.get("base")
    projection = mapping.get("projection")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError(f"{context}.name must be a non-empty string")
    if not isinstance(base, str) or not base.strip():
        raise ConfigError(f"{context}.base must be a non-empty string path")
    if not isinstance(projection, str) or not projection.strip():
        raise ConfigError(f"{context}.projection must be a non-empty string path")

    base_path = _configured_path(base)
    projection_path = _configured_path(projection)
    if _path_identity(base_path) == _path_identity(projection_path):
        raise ConfigError(
            f"{context} has conflicting paths: base and projection must not be the same ({base!r})"
        )

    policy = _parse_policy(mapping.get("policy"), context=f"{context}.policy")
    return DocumentConfig(name=name, base=base_path, projection=projection_path, policy=policy)


def _load_raw_config(path: Path) -> Any:
    # Import locally to avoid import cycles and keep module import light.
    from insister.document import load_document  # noqa: PLC0415

    try:
        return load_document(path)
    except FileNotFoundError as exc:
        raise ConfigError(f"Configuration file not found: {path}") from exc
    except Exception as exc:
        raise ConfigError(f"Failed to load configuration {path}: {exc}") from exc


def load_config(path: Path) -> InsisterConfig:
    """Load and validate an Insister controller configuration file.

    A Projection must not refer to the configuration file itself: publishing it
    would overwrite the controller's own configuration.
    """
    raw = _load_raw_config(path)
    mapping = _expect_mapping(raw, context="config")
    _reject_unknown_keys(mapping, allowed={"documents", "watch"}, context="config")

    docs_raw = mapping.get("documents")
    if not isinstance(docs_raw, list) or not docs_raw:
        raise ConfigError("config.documents must be a non-empty list")

    documents = tuple(_parse_document(item, index=i) for i, item in enumerate(docs_raw))

    names: set[str] = set()
    projection_ids: set[Path] = set()
    base_ids: set[Path] = set()
    config_id = _path_identity(path)
    for doc in documents:
        if doc.name in names:
            raise ConfigError(f"Duplicate document name: {doc.name!r}")
        names.add(doc.name)

        projection_id = _path_identity(doc.projection)
        base_id = _path_identity(doc.base)
        if projection_id == config_id:
            raise ConfigError(
                f"Conflicting configuration path: projection of document {doc.name!r} "
                f"refers to the Insister configuration file ({str(path)!r})"
            )
        if projection_id in projection_ids:
            raise ConfigError(f"Conflicting/duplicate projection path: {str(projection_id)!r}")
        if projection_id in base_ids or base_id in projection_ids:
            raise ConfigError(
                f"Conflicting document paths: base/projection paths overlap ({doc.name!r})"
            )
        projection_ids.add(projection_id)
        base_ids.add(base_id)

    watch = _parse_watch(mapping.get("watch"))
    return InsisterConfig(documents=documents, watch=watch)
