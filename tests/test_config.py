"""Tests for controller configuration loading and validation."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from insister.config import ConfigError, load_config


def _write(tmp_path: Path, name: str, content: str) -> Path:
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


def test_load_valid_config(tmp_path: Path) -> None:
    cfg = _write(
        tmp_path,
        "insister.yaml",
        """
documents:
  - name: openclaw
    base: /config/openclaw.yaml
    projection: /shared/openclaw.json
    policy:
      overrides:
        /mcp/servers: replace
watch:
  debounce_ms: 100
  reconcile_interval_seconds: 5
""",
    )

    config = load_config(cfg)

    assert len(config.documents) == 1
    doc = config.documents[0]
    assert doc.name == "openclaw"
    assert doc.base == Path("/config/openclaw.yaml")
    assert doc.projection == Path("/shared/openclaw.json")
    assert doc.policy.overrides == {"/mcp/servers": "replace"}
    assert config.watch.debounce_ms == 100
    assert config.watch.reconcile_interval_seconds == 5


def test_unknown_option_rejected(tmp_path: Path) -> None:
    cfg = _write(
        tmp_path,
        "c.yaml",
        """
documents:
  - name: a
    base: a.yaml
    projection: b.yaml
unexpected: true
""",
    )
    with pytest.raises(ConfigError, match=r"unknown|unexpected"):
        load_config(cfg)


def test_invalid_strategy_rejected(tmp_path: Path) -> None:
    cfg = _write(
        tmp_path,
        "c.yaml",
        """
documents:
  - name: a
    base: a.yaml
    projection: b.yaml
    policy:
      overrides:
        /x: append
""",
    )
    with pytest.raises(ConfigError, match=r"strategy|append"):
        load_config(cfg)


def test_invalid_path_rejected(tmp_path: Path) -> None:
    cfg = _write(
        tmp_path,
        "c.yaml",
        """
documents:
  - name: a
    base: a.yaml
    projection: b.yaml
    policy:
      overrides:
        no-slash: replace
""",
    )
    with pytest.raises(ConfigError, match=r"JSON Pointer|pointer|path"):
        load_config(cfg)


def test_duplicate_document_names_rejected(tmp_path: Path) -> None:
    cfg = _write(
        tmp_path,
        "c.yaml",
        """
documents:
  - name: same
    base: a.yaml
    projection: a.out.yaml
  - name: same
    base: b.yaml
    projection: b.out.yaml
""",
    )
    with pytest.raises(ConfigError, match=r"duplicate|name"):
        load_config(cfg)


def test_conflicting_projection_paths_rejected(tmp_path: Path) -> None:
    cfg = _write(
        tmp_path,
        "c.yaml",
        """
documents:
  - name: a
    base: a.yaml
    projection: /shared/out.yaml
  - name: b
    base: b.yaml
    projection: /shared/out.yaml
""",
    )
    with pytest.raises(ConfigError, match=r"conflict|duplicate|projection"):
        load_config(cfg)


def test_base_and_projection_same_path_rejected(tmp_path: Path) -> None:
    cfg = _write(
        tmp_path,
        "c.yaml",
        """
documents:
  - name: a
    base: /shared/same.yaml
    projection: /shared/same.yaml
""",
    )
    with pytest.raises(ConfigError, match=r"conflict|same"):
        load_config(cfg)


def test_aliased_base_and_projection_paths_rejected(tmp_path: Path) -> None:
    """Lexically different paths that resolve to the same file must conflict."""
    cfg = _write(
        tmp_path,
        "c.yaml",
        f"""
documents:
  - name: a
    base: {tmp_path}/sub/../same.yaml
    projection: {tmp_path}/same.yaml
""",
    )

    with pytest.raises(ConfigError, match=r"conflict|same"):
        load_config(cfg)


def test_aliased_projection_paths_rejected(tmp_path: Path) -> None:
    cfg = _write(
        tmp_path,
        "c.yaml",
        f"""
documents:
  - name: a
    base: {tmp_path}/a.base.yaml
    projection: {tmp_path}/out/../out.yaml
  - name: b
    base: {tmp_path}/b.base.yaml
    projection: {tmp_path}/out.yaml
""",
    )

    with pytest.raises(ConfigError, match=r"conflict|duplicate|projection"):
        load_config(cfg)


def test_document_paths_preserve_configured_segments(tmp_path: Path) -> None:
    """Configured paths must not collapse '..', which POSIX resolves after symlinks."""
    cfg = _write(
        tmp_path,
        "c.yaml",
        f"""
documents:
  - name: a
    base: {tmp_path}/sub/../base.yaml
    projection: {tmp_path}/out.yaml
""",
    )

    config = load_config(cfg)

    assert config.documents[0].base == Path(f"{tmp_path}/sub/../base.yaml")
    assert config.documents[0].projection == tmp_path / "out.yaml"


def test_contradictory_nested_overrides_rejected(tmp_path: Path) -> None:
    cfg = _write(
        tmp_path,
        "c.yaml",
        """
documents:
  - name: a
    base: a.yaml
    projection: b.yaml
    policy:
      overrides:
        /a: replace
        /a/b: union
""",
    )
    with pytest.raises(ConfigError, match=r"contradict|unreachable|replace"):
        load_config(cfg)


def test_conflicting_paths_through_different_symlinks_rejected(tmp_path: Path) -> None:
    """Two symlinks to the same file must be treated as the same document path."""
    target = _write(tmp_path, "target.yaml", "managed: 1\n")
    base_link = tmp_path / "base-link.yaml"
    projection_link = tmp_path / "projection-link.yaml"
    base_link.symlink_to(target)
    projection_link.symlink_to(target)

    cfg = _write(
        tmp_path,
        "c.yaml",
        f"""
documents:
  - name: app
    base: {base_link}
    projection: {projection_link}
""",
    )

    with pytest.raises(ConfigError, match=r"conflict|same"):
        load_config(cfg)


def test_conflicting_projection_paths_through_symlinks_rejected(tmp_path: Path) -> None:
    """Different documents must not share one file through symlink aliases."""
    target = _write(tmp_path, "target.yaml", "managed: 1\n")
    first = tmp_path / "first.yaml"
    second = tmp_path / "second.yaml"
    first.symlink_to(target)
    second.symlink_to(target)

    cfg = _write(
        tmp_path,
        "c.yaml",
        f"""
documents:
  - name: a
    base: {tmp_path}/a.base.yaml
    projection: {first}
  - name: b
    base: {tmp_path}/b.base.yaml
    projection: {second}
""",
    )

    with pytest.raises(ConfigError, match=r"conflict|duplicate|projection"):
        load_config(cfg)


def test_conflicting_paths_around_symlinked_directory_rejected(tmp_path: Path) -> None:
    """``link/..`` refers to the symlink target directory, not the link parent."""
    target_dir = tmp_path / "other" / "dir"
    target_dir.mkdir(parents=True)
    _write(tmp_path / "other", "base.yaml", "managed: 1\n")
    mount = tmp_path / "mount"
    mount.mkdir()
    (mount / "link").symlink_to(target_dir)

    cfg = _write(
        tmp_path,
        "c.yaml",
        f"""
documents:
  - name: app
    base: {mount}/link/../base.yaml
    projection: {tmp_path}/other/base.yaml
""",
    )

    with pytest.raises(ConfigError, match=r"conflict|same"):
        load_config(cfg)


def test_relative_and_absolute_aliases_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cwd-relative path and the equivalent absolute path must conflict."""
    cfg = _write(
        tmp_path,
        "c.yaml",
        f"""
documents:
  - name: app
    base: base.yaml
    projection: {tmp_path}/base.yaml
""",
    )
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ConfigError, match=r"conflict|same"):
        load_config(cfg)


def test_projection_same_as_config_file_rejected(tmp_path: Path) -> None:
    """A Projection must never overwrite the Insister configuration itself."""
    cfg = _write(
        tmp_path,
        "insister.yaml",
        f"""
documents:
  - name: app
    base: {tmp_path}/base.yaml
    projection: {tmp_path}/insister.yaml
""",
    )

    with pytest.raises(ConfigError, match=r"conflict|configuration"):
        load_config(cfg)


def test_projection_symlink_to_config_file_rejected(tmp_path: Path) -> None:
    """A symlink alias of the configuration file is the same Projection path."""
    cfg = _write(
        tmp_path,
        "insister.yaml",
        f"""
documents:
  - name: app
    base: {tmp_path}/base.yaml
    projection: {tmp_path}/config-link.yaml
""",
    )
    (tmp_path / "config-link.yaml").symlink_to(cfg)

    with pytest.raises(ConfigError, match=r"conflict|configuration"):
        load_config(cfg)


def test_projection_relative_alias_of_config_file_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cwd-relative Projection that names the configuration file must conflict."""
    monkeypatch.chdir(tmp_path)
    cfg = _write(
        tmp_path,
        "insister.yaml",
        """
documents:
  - name: app
    base: base.yaml
    projection: insister.yaml
""",
    )

    with pytest.raises(ConfigError, match=r"conflict|configuration"):
        load_config(cfg)


def test_projection_conflicts_with_symlinked_config_path(tmp_path: Path) -> None:
    """The configuration is compared by identity even when loaded through a symlink.

    Kubernetes-style mounts expose the configuration through a dynamic symlink.
    Validation resolves it, while the configured paths themselves stay intact.
    """
    real_cfg = _write(
        tmp_path,
        "insister.real.yaml",
        f"""
documents:
  - name: app
    base: {tmp_path}/base.yaml
    projection: {tmp_path}/insister.real.yaml
""",
    )
    cfg_link = tmp_path / "insister.yaml"
    cfg_link.symlink_to(real_cfg)

    with pytest.raises(ConfigError, match=r"conflict|configuration"):
        load_config(cfg_link)


def test_projection_hard_link_to_config_file_is_allowed(tmp_path: Path) -> None:
    """Hard links are not rejected, because publication replaces only the Projection entry.

    ``os.replace`` swaps the directory entry, so the configuration inode reached
    through its own path is never modified. Real path identity is unchanged.
    """
    cfg = _write(tmp_path, "insister.yaml", "placeholder: true\n")
    hard_link = tmp_path / "hard-link.yaml"
    os.link(cfg, hard_link)
    cfg.write_text(
        f"""
documents:
  - name: app
    base: {tmp_path}/base.yaml
    projection: {hard_link}
""",
        encoding="utf-8",
    )

    config = load_config(cfg)

    assert config.documents[0].projection == hard_link


def test_missing_projection_paths_do_not_conflict(tmp_path: Path) -> None:
    """Identity checks must not fail or collapse distinct missing paths."""
    cfg = _write(
        tmp_path,
        "c.yaml",
        f"""
documents:
  - name: app
    base: {tmp_path}/base.yaml
    projection: {tmp_path}/missing/out.json
  - name: other
    base: {tmp_path}/other-base.yaml
    projection: {tmp_path}/missing/other.json
""",
    )

    config = load_config(cfg)
    assert config.documents[0].projection == tmp_path / "missing" / "out.json"
    assert config.documents[1].projection == tmp_path / "missing" / "other.json"


def test_load_merge_keys_policy(tmp_path: Path) -> None:
    cfg = _write(
        tmp_path,
        "insister.yaml",
        """
documents:
  - name: app
    base: /config/base.yaml
    projection: /shared/app.yaml
    policy:
      merge_keys:
        /servers: id
""",
    )

    config = load_config(cfg)

    assert config.documents[0].policy.merge_keys == {"/servers": "id"}


def test_policy_unknown_key_rejected(tmp_path: Path) -> None:
    cfg = _write(
        tmp_path,
        "insister.yaml",
        """
documents:
  - name: app
    base: /config/base.yaml
    projection: /shared/app.yaml
    policy:
      merge_key:
        /servers: id
""",
    )

    with pytest.raises(ConfigError, match=r"(?i)unknown|unexpected"):
        load_config(cfg)


def test_merge_keys_non_string_rejected(tmp_path: Path) -> None:
    cfg = _write(
        tmp_path,
        "insister.yaml",
        """
documents:
  - name: app
    base: /config/base.yaml
    projection: /shared/app.yaml
    policy:
      merge_keys:
        /servers: 42
""",
    )

    with pytest.raises(ConfigError, match=r"non-empty string|string"):
        load_config(cfg)


def test_load_extended_merge_keys_policy(tmp_path: Path) -> None:
    """Config accepts wildcards, composite identities, and nested identity pointers."""
    cfg = _write(
        tmp_path,
        "insister.yaml",
        """
documents:
  - name: app
    base: /config/base.yaml
    projection: /shared/app.yaml
    policy:
      overrides:
        /servers/*/tags: replace
      merge_keys:
        /servers: id
        /servers/*/disks: dev
        /items: [name, namespace]
        /objects: /metadata/name
""",
    )

    config = load_config(cfg)
    policy = config.documents[0].policy

    assert policy.overrides == {"/servers/*/tags": "replace"}
    assert policy.merge_keys == {
        "/servers": "id",
        "/servers/*/disks": "dev",
        "/items": ("name", "namespace"),
        "/objects": "/metadata/name",
    }


def test_merge_keys_list_item_non_string_rejected(tmp_path: Path) -> None:
    """Every component of a composite identity must be a non-empty string."""
    cfg = _write(
        tmp_path,
        "insister.yaml",
        """
documents:
  - name: app
    base: /config/base.yaml
    projection: /shared/app.yaml
    policy:
      merge_keys:
        /servers: [id, 42]
""",
    )

    with pytest.raises(ConfigError, match="string"):
        load_config(cfg)


def test_merge_keys_empty_list_rejected(tmp_path: Path) -> None:
    """An empty composite identity is rejected."""
    cfg = _write(
        tmp_path,
        "insister.yaml",
        """
documents:
  - name: app
    base: /config/base.yaml
    projection: /shared/app.yaml
    policy:
      merge_keys:
        /servers: []
""",
    )

    with pytest.raises(ConfigError, match="non-empty"):
        load_config(cfg)
