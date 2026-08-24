# Component Registry CLI Wrapper - Implementation Specification

## Purpose

Implement a **thin CLI wrapper** that talks to a remote Component Registry
server via **SSH** (or a local admin entrypoint).

The CLI **does not contain domain logic**. It only:

* parses CLI arguments
* normalizes input files (upload)
* constructs a protocol stream
* sends the stream to the remote admin executor via SSH

All validation and processing happens **server-side**.

---

# Architecture

```
CLI (local)
   │
   │ normalize inputs (upload)
   ▼
[protocol stream]
   │
   ▼
ssh <server> /opt/cr/admin/entrypoint.py
   │
   ▼
Admin executor (server)
```

The CLI **only sends a framed stream** to the server. Admin stdout for
`list`/`info`/`delete` is forwarded to the CLI stdout.

---

# CLI Responsibilities

The CLI must:

1. Parse command-line arguments.
2. Build a **JSON configuration object** tagged with `"command"`.
3. For `upload`, normalize file inputs into a **tar stream**.
4. Create a **framed protocol stream**:

   ```
   [8 byte big-endian length][json config][tar stream?]
   ```
5. Open an **SSH subprocess** (or local entrypoint) and pipe the stream to it.

The CLI **must not** perform:

* database access
* version validation
* dependency resolution
* compression decisions
* schema validation

Those belong to the server.

---

# Command Interface

Commands:

```
cr upload [OPTIONS] <inputs...>
cr delete [-y] <entity> <spec> | <spec>
cr list [--json] --all component
cr list [--json] <entity> <spec> | <spec>
cr info [--json] <entity> <spec> | <spec>
```

`entity` is `component`, `release`, or `target` for `delete`/`list`, and also
`artifact` for `info`.

`entity` only needs to be given explicitly when it can't be inferred from the
shape of `spec` — that is, when `spec` is a bare numeric id, or when `entity`
and `spec` are both given. Otherwise a single `spec` argument suffices, and
its entity kind is inferred from its shape:

* no `:`, `@`, `#`, or `/` → `component`
* `component:version` (contains `:`, no `@`) → `release`
* `component:version@os[/arch]` (contains `@`; at most one `/` in the
  `os[/arch]` segment) → `target`
* a storage path (contains more than one `/`) → `artifact`

A bare numeric id is ambiguous across entity kinds, so it always requires the
explicit two-argument form, e.g. `cr list component 7`. A value with exactly
one `/` and none of `:`, `@` also matches none of the shapes above and
likewise requires an explicit entity.

To list every component, use `cr list --all component`. `--all` is only
supported for entity `component`; `list release`/`list target` always
require a spec.

`spec` is either a numeric id or a natural-key string:

```
COMPONENT[:VERSION[@OS[/ARCH]][#CONSTRAINT]...]
```

For artifacts, `spec` is an id or a storage path. In the `@OS[/ARCH]` segment,
`any` means no restriction (for example `@any/any`, `@windows`, `@/amd64`).

`delete` prompts for confirmation (`[y/N]`) before opening a connection unless
`-y/--yes` is given. `list`/`info` print human-readable text by default;
`--json` selects machine-readable output.

Upload example:

```
cr upload \
  --component ffmpeg \
  --version 7.1.1 \
  --os windows \
  --arch amd64 \
  ./build
```

Query/delete examples:

```
cr list --all component
cr list ffmpeg
cr info ffmpeg:7.1.1 --json
cr delete ffmpeg:7.1.1@windows/amd64#windows_major:>=10 -y
cr info ffmpeg/7.1.1/windows-amd64/base/bin/ffmpeg.exe.gz
cr list component 7
```

Another upload example:

```
cr upload \
  --component app \
  --version 1.4.0 \
  ./bin/app ./lib
```

---

# CLI Arguments

## Shared transport flags

```
--server <server-name>
--local
--remote-path <path>
-q/--quiet
```

`--local` requires `--remote-path` (and vice versa) and runs the admin
entrypoint as a local subprocess instead of SSH.

## `upload`

Required:

```
--component <name>
--version <version>
--os <target-os>
--arch <target-arch>
```

Optional:

```
--constraint <name>:(=|>=|<=)<value>
--dependency [<os>[/<arch>]@]<component>[:<clause>[:(stable|any)]][,<clause>[:(stable|any)]][#<constraint>]...
--server <server-name>
```

`--dependency` forms:

* `<component>` - fully unbounded; the newest compatible version is chosen.
* `<component>:=<version>[:(stable|any)]` - exact pin.
* `<component>:>=<min>[:(stable|any)]` - inclusive lower bound.
* `<component>:<=<max>[:(stable|any)]` - inclusive upper bound.
* `<component>:>=<min>[:(stable|any)],<=<max>[:(stable|any)]` - inclusive range. Bound clauses may appear in either order.

Omitting a lower or upper clause leaves that side unbounded. `any` and an omitted flag mean no stability restriction; `stable` requires a stable release at that clause. `<` and `>` exclusive bounds are not supported. Numeric constraints use `>=`, `<=`, or `=`; string constraints use `=` only.

The optional scope prefix `[<os>[/<arch>]@]` scopes a dependency edge to a platform. `windows@component` means Windows with any architecture; `windows/x64@component` pins both OS and arch. Omitting the prefix leaves the edge unconditional. On upload `--os`/`--arch` and in dependency scopes, the sentinel `any` means no restriction (stored as SQL NULL).

Inputs:

```
<inputs...>
```

Each input can be:

* file
* directory
* archive

## `delete` / `list` / `info`

```
cr delete [-y/--yes] [--force] <entity> <spec> | <spec>
cr list [--json] --all component
cr list [--json] <entity> <spec> | <spec>
cr info [--json] <entity> <spec> | <spec>
```

`entity` only needs to be given explicitly when it can't be inferred from
`spec`'s shape (a bare numeric id, or a value with exactly one `/` and none
of `:`/`@`) — see the shape rules above. `cr list --all component` lists
every component; `--all` is only supported for entity `component`. `list
release` and `list target` always require a spec.

`--force` is required when deleting a component that other targets still
depend on. Without it the admin rejects the delete and lists the dependents.
`-y/--yes` only skips the local confirmation prompt.

---

# Configuration Object

Every command JSON includes a tagged `"command"` field (`upload`, `delete`,
`list`, or `info`). Untagged payloads are rejected.

Upload example:

```json
{
  "command": "upload",
  "component": "app",
  "version": "0.2.9",
  "target": {
    "os": "windows",
    "arch": "amd64",
    "constraints": [
      {"type": "range", "name": "windows_major", "min": 10, "max": null}
    ]
  },
  "dependencies": [
    {"component": "ffmpeg", "version": "7.1.1"},
    {"component": "plugin"},
    {"component": "plugin", "min": null, "max": "0.2.9"},
    {"component": "plugin", "min": "0.2.10", "max": null, "min_require_stable": true}
  ]
}
```

Exact pins keep `component` + `version` (and optional `require_stable`). Component-only dependencies omit version bounds. Ranges send `min` / `max` (JSON `null` for an unbounded side) and optional per-bound `min_require_stable` / `max_require_stable`.

Delete/list/info payloads identify a row by `id` alone, or by the natural-key
fields for that entity (`component`, `version`, `os`, `arch`, optional
`constraints`, or `storage_path` for artifacts). `list component` with no
identifying fields lists every component. `list`/`info` also carry
`json: true|false`. `delete` carries `force: true|false`; when deleting a
component that other targets depend on, `force` must be true or the admin
rejects the request.

The CLI **does not validate** the semantic meaning of version strings.

---

# Protocol Format

The CLI sends a **single stream** over SSH.

```
STREAM
────────────────────────────
uint64_be json_length
json config bytes
[tar stream]   # upload only
────────────────────────────
```

`delete`, `list`, and `info` send only the length-prefixed JSON config, then
close stdin. Admin stdout for those commands is forwarded to the CLI stdout.

### Header

* 8-byte unsigned big-endian integer
* length of the JSON configuration

Example in Python:

```python
struct.pack(">Q", len(config_bytes))
```

---

# File Normalization

All upload inputs must be converted to a **single tar stream**.

Use Python `tarfile` streaming mode:

```
mode="w|"
```

Requirements:

* preserve file permissions
* preserve directory structure
* do not use temporary files
* stream directly to the SSH stdin

Example behavior:

```
inputs:
  ./build
  ./extra/file.txt

tar stream:
  build/...
  extra/file.txt
```

---

# SSH Execution

The CLI runs the remote executor using `ssh`.

Example:

```
ssh <host> /opt/cr/admin/entrypoint.py
```

The protocol stream is piped to **stdin** of the remote process.

Implementation example:

```python
subprocess.Popen(
    ["ssh", host, "/opt/cr/admin/entrypoint.py"],
    stdin=subprocess.PIPE,
)
```

The CLI writes the framed stream to `stdin`.

---

# Server Configuration

The CLI should allow specifying a server alias.

Example:

```
cr upload --server prod ./build
```

Configuration file:

```
~/.config/cr/config.toml
```

Example:

```toml
[servers.prod]
host = "cr.example.org"
path = "/opt/cr/admin/entrypoint.py"
```

Default server may be defined.

---

# Error Handling

The CLI should:

* exit if SSH returns non-zero exit code
* forward remote stderr output to local stderr
* print minimal errors locally

Admin exit codes include:

* `14` — no matching row (`NotFoundError`)
* `15` — ambiguous target natural key (`AmbiguousError`)

---

# Security Constraints

The CLI must ensure paths added to the tar stream are safe:

Reject:

```
absolute paths
paths containing ".."
```

`delete` confirmation is local and is not suppressed by `-q`.

---

# Implementation Structure

Suggested module layout:

```
cli/
 ├─ main.py
 ├─ args.py
 ├─ protocol.py
 ├─ tar_stream.py
 └─ ssh_transport.py
```

Responsibilities:

| File               | Responsibility             |
| ------------------ | -------------------------- |
| `main.py`          | command orchestration      |
| `args.py`          | argument parsing           |
| `protocol.py`      | framing `[len][json][tar]` |
| `tar_stream.py`    | tar normalization          |
| `ssh_transport.py` | SSH subprocess             |

---

# Dependencies

The CLI should use **only the Python standard library**.

Allowed modules:

```
argparse
json
struct
subprocess
tarfile
pathlib
sys
```

No external dependencies.

---

# Design Goals

* extremely thin wrapper
* streaming upload (no temp files)
* minimal dependencies
* server performs all validation
* future protocol extensibility

---

# Expected Implementation Size

Rough estimate:

```
~300 lines of Python
```
