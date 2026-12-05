# Insister

Insister is a lightweight declarative configuration reconciler for mutable structured configuration files.

It lets an external administrator enforce selected configuration values while the application keeps owning and editing its own config file. The application does not need plugins, SDKs, or any awareness of Insister.

Insister is designed to run as an independent process (typically a sidecar container) with access to a shared writable configuration directory.

## Problem

Many applications store configuration in a file they also rewrite at runtime. Traditional approaches are awkward:

- Mounting the file read-only breaks applications that need to persist their own settings.
- Copying config once at startup does not enforce values continuously.
- Forking/patching the application couples deployment policy to application code.

Insister keeps the application's config writable, but continuously reconciles selected values back to a declarative base.

## Programmatic usage

The reconciliation engine is usable as a small Python library (no CLI/watchdog side effects):

```python
from insister import MergePolicy, reconcile

base = {"service": {"port": 8080}, "tags": ["prod"]}
projection = {"service": {"port": 9000, "debug": True}, "tags": ["prod", "local"]}

result = reconcile(base, projection, MergePolicy())
# {'service': {'port': 8080, 'debug': True}, 'tags': ['prod', 'local']}
```

Public API: `reconcile(base, projection, policy=None)`, `MergePolicy(overrides={...})`, `__version__`.

## Architectural model

Insister works with two persistent documents:

- **Base** — declaratively managed configuration. Insister never modifies it.
- **Projection** — the complete application-facing configuration. The application may read and write it.

**Overlay** is only a logical concept: the unmanaged part of Projection. Insister does **not** store Overlay as a separate file, database, or shadow state.

Reconciliation is:

```text
Projection = Reconcile(Base, Projection, Policy)
```

The same operation handles changes to Base or Projection.

## Ownership semantics

- Adding a value to Base establishes declarative ownership of that value.
- Changing a value in Base updates the corresponding value in Projection.
- Removing a value from Base releases declarative ownership **without deleting** the current value from Projection.
- Changes to unmanaged values in Projection are preserved.
- Changes to managed values in Projection are corrected.
- Managed values removed from Projection are restored.
- Unmanaged values removed from Projection remain removed.

Important: removing a declarative requirement is **not** a request to delete the corresponding configuration value.

Insister does not keep historical ownership tracking, shadow values, or a persistent overlay. Decisions are based only on the current Base, current Projection, and policy.

## Merge strategies

Exactly two strategies are supported:

- `union`
- `replace`

Default strategies:

| Value type | Default strategy |
|---|---|
| Object | `union` |
| Array | `union` |
| String | `replace` |
| Number | `replace` |
| Boolean | `replace` |
| Null | `replace` |

Objects and arrays support both strategies. Scalars support only `replace`.

### Union

**Objects**

- Recursively merge properties.
- Preserve properties not managed by Base.
- Apply the effective strategy to each conflicting child value.

**Arrays**

- Preserve existing elements in Projection.
- Ensure every mandatory element from Base is present.
- Restore mandatory elements removed from Projection.
- Allow additional elements.
- Do not unnecessarily reorder existing elements.
- Append missing mandatory elements in Base order.
- Do not introduce additional duplicates during reconciliation.

Array membership uses structural equality. Booleans are not treated as numeric values (`true` is not `1`).

### Replace

The entire value/subtree is determined by Base.

- Objects: additional properties are not permitted.
- Arrays: exact contents and order are determined by Base.
- Scalars: value is determined by Base.

A parent subtree governed by `replace` is authoritative in its entirety.

### Type conflicts

If Base and Projection contain different types at the same location, Base takes precedence.

## Supported formats

Insister supports:

- JSON (`.json`)
- JSON5 (`.json5`)
- YAML (`.yaml`, `.yml`)

Base and Projection may use different formats. The merge engine operates on a common JSON-compatible data model:

- objects with string keys
- arrays
- strings
- finite numbers
- booleans
- null

Insister rejects unsupported or ambiguous structures (for example: duplicate keys, non-string YAML mapping keys, unsupported YAML tags, cyclic structures, non-finite numbers, or YAML values that do not map to JSON-compatible semantics).

Comments/formatting/anchors are not preserved. Semantically unchanged documents are not rewritten.

## Controller configuration

Insister uses a separate declarative configuration file (YAML/JSON/JSON5). Do not embed Insister metadata into Base or Projection.

Example:

```yaml
documents:
  - name: openclaw
    base: /config/openclaw.yaml
    projection: /shared/openclaw.json

    policy:
      overrides:
        /mcp/servers: replace
        /agents/entries/socrates/tools/allow: replace

watch:
  debounce_ms: 100
  reconcile_interval_seconds: 5
```

### Configuration reference

Top-level:

- `documents` (required, non-empty list): managed document pairs.
- `watch` (optional):
  - `debounce_ms` (integer, default `100`): coalesce bursty filesystem events.
  - `reconcile_interval_seconds` (number, default `5`): periodic fallback reconciliation.

Document entry:

- `name` (string, required): unique document identifier.
- `base` (path, required): declarative Base document.
- `projection` (path, required): application-facing Projection document.
- `policy` (optional):
  - `overrides` (mapping): JSON Pointer path -> `union` or `replace`.

Policy paths use JSON Pointer syntax (RFC 6901), including escaping (`~0` for `~`, `~1` for `/`).

Configuration is validated strictly: unknown options, invalid strategies, invalid JSON Pointers, duplicate document names, duplicate/conflicting document paths, and contradictory nested overrides are rejected.

## CLI

```bash
insister --version

# Validate configuration
insister validate --config /config/insister.yaml

# One-shot reconciliation
insister reconcile --config /config/insister.yaml --once

# Continuous reconciliation (watch + periodic fallback)
insister reconcile --config /config/insister.yaml --readiness-file /state/ready

# Container health check
insister health --readiness-file /state/ready
```

Exit codes:

- `0` — success / ready
- `1` — reconciliation/health failure
- `2` — invalid configuration or CLI usage error

Signals `SIGTERM` and `SIGINT` are handled gracefully in continuous mode.

## Docker deployment

The image is designed for sidecar use:

- runs as non-root user (`10001:10001`)
- supports read-only container root filesystem
- no extra Linux capabilities required
- no privileged mode, no Docker socket, no host PID namespace
- no network access required for normal reconciliation
- writable mounted directories are used for projection/state

Published image (on releases): `ghcr.io/disafronov/insister`

### Docker run example

```bash
docker run --rm \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges:true \
  --user 10001:10001 \
  -v "$PWD/examples/config:/config:ro" \
  -v "$PWD/state:/shared" \
  -v "$PWD/run:/state" \
  ghcr.io/disafronov/insister:latest \
  reconcile --config /config/insister.yaml --readiness-file /state/ready
```

### Kubernetes sidecar example

See [`examples/kubernetes/sidecar.yaml`](examples/kubernetes/sidecar.yaml). It demonstrates:

- Insister as a sidecar container in the same Pod
- read-only ConfigMap mount for Base/Insister config (`/config`)
- shared writable `emptyDir` for Projection (`/shared`)
- readiness probe via `insister health --readiness-file ...`
- non-root container, read-only root filesystem, dropped capabilities

Kubernetes ConfigMap/Secret volume updates are handled as directory updates (symlink swaps); periodic reconciliation also covers missed events.

### Docker Compose example

See [`examples/docker-compose.yaml`](examples/docker-compose.yaml). It demonstrates:

- read-only Base/Insister config mount (`/config`)
- shared writable volume for Projection (`/shared`)
- application reading/writing Projection
- Insister readiness before application startup (`service_healthy`)
- continuous reconciliation while both containers run

Mount shared directories (not individual projection files) when atomic replacement is used.

### OpenClaw integration example

Insister is application-agnostic. For OpenClaw, mount OpenClaw's config directory as a shared writable volume and point Insister's Base/Projection at the desired files:

```yaml
# /config/insister.yaml
documents:
  - name: openclaw
    base: /config/openclaw.base.yaml
    projection: /shared/openclaw.json
    policy:
      overrides:
        /mcp/servers: replace
```

```yaml
# docker-compose snippet
services:
  insister:
    image: ghcr.io/disafronov/insister:latest
    read_only: true
    user: "10001:10001"
    cap_drop: ["ALL"]
    security_opt: ["no-new-privileges:true"]
    volumes:
      - ./config:/config:ro
      - openclaw-data:/shared
      - insister-state:/state
    command: ["reconcile", "--config", "/config/insister.yaml", "--readiness-file", "/state/ready"]

  openclaw:
    image: ghcr.io/openclaw/openclaw:latest
    depends_on:
      insister:
        condition: service_healthy
    volumes:
      - openclaw-data:/shared

volumes:
  openclaw-data:
  insister-state:
```

The OpenClaw image/paths above are illustrative; adjust them to your deployment.

### Shared volume permissions

When Insister and the application run as different users, ensure the shared writable volume is readable/writable by both. Prefer a shared group/GID or a volume initialized with compatible ownership. Do not use unnecessarily permissive modes.

## Error and recovery behavior

- **Invalid Base**: invalid declarative config is not applied; a valid Projection is not overwritten; the error is logged and reconciliation retries on the next change/interval.
- **Invalid Projection**: Insister does not silently discard unmanaged configuration. Transient incomplete writes may settle on subsequent retries; persistent parse failures are reported.
- **Missing Projection**: Projection is initialized from Base. Unmanaged values cannot be reconstructed from Base alone.
- **Missing Base**: treated as an error (not an empty declarative config).

Insister writes Projection atomically (temp file + fsync + atomic replace) and avoids rewriting semantically unchanged documents.

## Concurrency and limitations

Insister provides eventual consistency, not strict write prevention.

- An application may temporarily write and apply a value that Insister later corrects.
- Insister cannot reverse external side effects caused by temporarily applied configuration.
- Between reading Projection and publishing a reconciled result, the file may change. Insister detects changes and retries reconciliation, but this optimistic check does not eliminate all races.
- Atomic replacement changes file inode/metadata semantics; mount shared directories (not single files) in containers.
- Comments/formatting are not preserved.

## Security boundary

Insister is a reconciliation controller, not an authorization mechanism. Do not rely on it to prevent unauthorized actions or to guarantee that disallowed values are never observed by an application.

## Development

This project uses [uv](https://docs.astral.sh/uv/).

```bash
make install
make lint
make typecheck
make test
make build
```

Or run everything:

```bash
make all
```

Run a focused test:

```bash
uv run python -m pytest -v tests/test_merge.py::test_ownership_transition_as_specified
```

## License

Apache-2.0. See [LICENSE](LICENSE).
