# Insister

Insister is a lightweight declarative configuration reconciler for mutable structured configuration files.

It lets an external administrator enforce selected configuration values while the application keeps owning and editing its own config file. The application does not need plugins, SDKs, or any awareness of Insister.

Insister is designed to run as an independent process (typically a sidecar container) with access to a shared writable configuration directory.

## Problem

Many applications store configuration in a file they also rewrite at runtime. Traditional approaches are awkward:

- Mounting the file read-only breaks applications that need to persist their own settings.
- Copying config once at startup does not enforce values continuously.
- Include/drop-in mechanisms require application support, and applications that manage their own config often stop writing to anything covered by an include, so the application loses ownership of that part of its configuration.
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

Public API: `reconcile(base, projection, policy=None)`, `MergePolicy(overrides={...}, merge_keys={...})`, `__version__`.

`reconcile` returns a new document that is independent from `base` and `projection`: it never contains caller-owned containers, so mutating the result never mutates the inputs. Internal sharing is not part of the contract: when the inputs share mutable subtrees (for example YAML anchors), the result may share them too, and mutating one occurrence can then affect another. Reconciliation does not introduce new sharing between subtrees that were independent in the inputs. `copy.deepcopy` a result subtree before mutating it if it must be isolated from other occurrences.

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

Array membership uses structural equality by default. Booleans are not treated as numeric values (`true` is not `1`).

**Arrays of objects with an identity**

For arrays of objects, structural equality is usually the wrong identity: updating a managed element (for example, changing a server's port) would otherwise append a duplicate instead of updating the existing element. Declare the identity with `merge_keys`:

```python
policy = MergePolicy(merge_keys={"/servers": "id"})
base = {"servers": [{"id": 1, "port": 80}]}
projection = {"servers": [{"id": 1, "port": 9999}, {"id": 2, "port": 8080}]}
reconcile(base, projection, policy)
# {'servers': [{'id': 1, 'port': 80}, {'id': 2, 'port': 8080}]}
```

An identity is one or more components:

- a field name: `"id"`;
- a JSON Pointer relative to the element (mappings only): `"/metadata/name"`;
- a sequence of components for a composite identity: `["name", "namespace"]`.

```python
policy = MergePolicy(merge_keys={"/items": ["/metadata/namespace", "name"]})
```

With a merge key:

- Managed elements are matched to the first Projection element with the same identity and merged recursively in place (managed fields win).
- Unmatched Projection elements are preserved in place.
- Unmatched managed elements are appended in Base order.
- Duplicate Projection elements are preserved; only the first match is updated.
- Projection elements without the complete identity are left untouched.

`merge_keys` is validated strictly against Base: the path must reference an array, every element must be an object, every identity component must resolve to a scalar, and element identities must be unique within each array. A merge key that can never run (every matching path is covered by a `replace` strategy) is rejected as contradictory; partially shadowed merge keys are allowed.

### Wildcard policy paths

Policy paths (`overrides` and `merge_keys`) may contain `*`, which matches exactly one token: an array index or a mapping key. This is how a policy addresses values inside arrays, whose indices are dynamic:

```python
policy = MergePolicy(
    merge_keys={"/servers": "id", "/servers/*/disks": "dev"},
    overrides={"/servers/*/tags": "replace"},
)
```

- `*` matches exactly one token at that position.
- The most specific matching pattern (the one with the most literal tokens) wins; exact paths are the most specific.
- Numeric index tokens address **Base positions**. Policy is validated against Base, and identity-matched arrays are merged using the Base element's index, so exact-index rules stay stable when Projection elements are reordered or extra unmanaged elements are present. Array index tokens are canonical RFC 6901 tokens: ASCII digits without leading zeroes. Non-ASCII digit strings are mapping keys only. Prefer `*` where an index is not essential.
- Equally specific overlapping wildcard patterns with different values are rejected as ambiguous.
- For `overrides`, a pattern that matches nothing in Base is a no-op. For `merge_keys`, a pattern that matches nothing is an error unless the expansion ends in an existing empty container (nothing to validate yet); a pattern whose literal prefix is absent from Base is always an error.
- A rule is rejected only when it is **wholly unreachable**: every path it could match is governed by a `replace` strategy (at a strict prefix, or at the target itself for merge keys). Partially shadowed rules stay valid and are applied and validated only where reachable; a more specific `union` exception keeps a nested rule reachable. Per Base path only the effective (most specific) merge key is validated, and paths under a replaced ancestor are skipped because the walk never reaches them. Reachability analysis is bounded: when the representative-path space is too large, rules are conservatively accepted rather than rejected.
- A literal mapping key `*` cannot be addressed by a policy path.
- An override for a field inside an array element only takes effect when that array is merged by identity (`merge_keys`); otherwise array elements are treated atomically.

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

YAML anchors and aliases are supported. Aliased subtrees stay shared in memory and there is no fixed document-size limit. Memoization avoids repeated traversal of shared subtrees in document validation, structural hashing, and equality comparisons of container pairs that have already compared equal. This is not a general guarantee for all reconciliation work: path-dependent merge traversal, wildcard policy expansion, and JSON/JSON5 serialization can still scale with the expanded logical size of an alias-heavy document. Alias cycles are rejected. YAML serialization keeps sharing via anchors; JSON and JSON5 have no aliases, so serializing a shared document expands it.

Comments, formatting, and original anchor names are not preserved. Semantically unchanged documents are not rewritten.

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
      merge_keys:
        /providers: id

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
  - `merge_keys` (mapping): JSON Pointer path to an array -> element identity. The identity is a field name, a JSON Pointer relative to the element, or a list of components (for example `{"/servers": "id", "/items": ["name", "namespace"]}`).

Policy paths use JSON Pointer syntax (RFC 6901), including escaping (`~0` for `~`, `~1` for `/`), with the `*` extension: it matches exactly one token (an array index or a mapping key), which is how policy addresses elements of dynamically indexed arrays (for example `/servers/*/disks`).

Configuration is validated strictly: unknown options, invalid strategies, invalid JSON Pointers, duplicate document names, duplicate/conflicting document paths, and contradictory nested overrides are rejected. A Projection that resolves to the Insister configuration file itself is rejected at startup, so the controller does not intentionally overwrite its own configuration. Path conflicts are validated statically at startup using symlink-resolved identities. The filesystem can change after startup (for example, symlink retargeting or remounts), so this check cannot guarantee that two configured paths never refer to the same file later.

Runtime notes:

- Policy/configuration is immutable after startup. To change `policy`, document paths, or watch settings, restart the Insister process/container.
- Base and Projection are re-read from disk on every reconciliation pass.
- Document paths are interpreted relative to the process working directory, not the configuration file directory. Prefer absolute paths, especially in containers.
- Configured paths are used as written: `..` is not collapsed lexically, because POSIX applies `..` after resolving symlinks. For example, `link/../file` follows the symlink target directory.
- For Kubernetes ConfigMap/Secret mounts, updates may appear as directory/symlink swaps. Insister watches configured parent directories and also runs periodic reconciliation, so updates are applied without restart. Convergence is eventual: the periodic interval is a fallback trigger, not a hard wall-clock deadline, so processing time, errors, and retries can delay it.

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
- `1` — reconciliation/health failure (including invalid Base/Projection or reconciliation errors in one-shot mode), or a stale readiness file that cannot be removed at startup
- `2` — invalid configuration, CLI usage error, or a readiness file path that conflicts with the configuration or a managed document path

Readiness (`--readiness-file` / `insister health`) aggregates each document's latest reconciliation outcome: it is ready when every configured document's most recent reconciliation succeeded. If any document fails, readiness becomes not ready; it is restored as soon as that document reconciles successfully again, without requiring a subsequent full pass. In continuous mode Insister keeps running and retries via watch/periodic reconciliation.

The readiness file must be a separate path. Insister refuses to start when `--readiness-file` refers to the configuration file, to the Base or Projection of any document, or to the same file through a relative path, `..`, symlink, or hard link (exit code `2`). Conflict checks run before any file is removed or written, so the conflicting file is never modified.

The readiness marker is published by a polling thread, so `insister health` can briefly lag the controller state after a readiness change. A stale readiness file from a previous run is removed at startup. If it cannot be removed, the run fails with exit code `1` rather than starting with an unreliable readiness state. While running, failed removals are retried and are never logged as successful; a failed publication that already created the marker is cleaned up when readiness is lost, so only a persistent filesystem failure can leave a stale marker behind. An abnormal termination (for example `SIGKILL`, a crash, or an OOM kill) bypasses cleanup and can leave a stale marker behind; `insister health` then reports ready even though the controller is gone. The next start with a valid configuration removes it before reconciling.

When the configuration itself is invalid, the configured Base and Projection paths are unknown, so the readiness path cannot be proven safe to remove. Insister leaves it untouched in that case: a stale marker may survive a failed start, but a managed file is never deleted to clean readiness.

`insister health` reports ready only when the readiness path is a regular file (a symlink to one is followed). Directories and other non-regular filesystem objects are not treated as a readiness marker.

Signals `SIGTERM` and `SIGINT` are handled gracefully in continuous mode. Shutdown cancels queued debounce timers and waits for an in-flight reconciliation (including one that was running when the signal arrived) to finish before exiting.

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

- Insister as a **native sidecar** (`initContainers` with `restartPolicy: Always`, Kubernetes 1.29+)
- read-only ConfigMap mount for Base/Insister config (`/config`)
- shared writable `emptyDir` for Projection (`/shared`)
- startup/readiness probe via `insister health --readiness-file ...`
- non-root containers, read-only root filesystem (Insister), dropped capabilities
- shared-volume permissions via same UID/GID + `fsGroup`
- `automountServiceAccountToken: false` (Insister does not need Kubernetes API access)

Notes:

- The native sidecar form ensures Insister starts before regular app containers. If you target an older Kubernetes version, use an equivalent startup-ordering mechanism supported by your cluster and keep the readiness check.
- Kubernetes ConfigMap/Secret volume updates are handled as directory updates (symlink swaps); periodic reconciliation also covers missed events.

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

Insister and the application must both be able to read and write the Projection file and its parent directory (atomic replace creates a temp file and renames it in the same directory).

Recommended:

- Run Insister and the application as the same UID/GID when possible.
- In Kubernetes, set `podSecurityContext.runAsUser/runAsGroup/fsGroup` consistently.
- In Docker Compose, use a shared `user:` and/or a small init-permissions step that `chown`s the shared volume to that UID/GID.
- Keep the volume/group writable for that UID/GID; avoid world-writable modes (`0777`).

Notes:

- Insister creates a missing Projection file with mode `0600` by default (then enforces managed content). Existing file permissions are preserved on overwrite.
- Existing Projection ownership (UID/GID) is preserved as well, and setuid/setgid bits survive the ownership change because mode is applied after `chown()`.
- The prepared file's attributes are verified before publication. If the required mode or ownership cannot be preserved (for example a `chown()` that the running user is not allowed to perform to a different owner), the existing Projection is left untouched and reconciliation reports an error; a temporary file is never published with unexpected attributes.
- Preserving ACLs, extended attributes, and SELinux labels is not part of this contract.
- The published image runs as non-root UID/GID `10001:10001` by default; examples may use an explicit UID/GID to match the application image.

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
- Projection writes are published with atomic replacement (`temp file + fsync + rename`) in the same directory. Before publication, Insister prepares the replacement temp file, then re-reads the Projection and retries reconciliation within the current pass (bounded) if it changed. This minimizes the lost-update window, but it does not eliminate it completely: without cooperation from external writers there is no portable filesystem primitive for atomic compare-and-swap replacement of an existing path. For example, Linux `renameat2` `RENAME_NOREPLACE` cannot replace an existing file, and `RENAME_EXCHANGE` swaps paths rather than conditionally publishing new content.
- If a concurrent write happens in the remaining window between the final pre-commit check and `os.replace()`, that write can still be overwritten. A later watch/periodic reconciliation pass will reconcile managed values again, but it cannot restore unmanaged data that was already lost.
- Atomic replacement changes file inode/metadata semantics; mount shared directories (not single files) in containers.
- Comments/formatting are not preserved.
- Filesystem events are coalesced per document: at most one scheduled reconciliation runs for a document at a time, and events observed during it collapse into a single follow-up pass after the remaining debounce window. Periodic reconciliation is independent and may repeat a pass; duplicate passes are bounded and idempotent.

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

