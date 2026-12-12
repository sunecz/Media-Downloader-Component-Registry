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
ssh <server> /opt/cr/admin/entrypoint.sh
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
cr info [--json] [--resolve <os>/<arch>[#<constraint>...]] <entity> <spec> | <spec>
cr channel set <channel> <component>:<version>
cr channel unset <channel> <component>
cr channel list [<component>] [--json]
cr channel info <channel> [<component>] [--json]
cr channel delete <channel> [-y]
cr dependency set [-y] [--dry-run] [--no-add] [--json] <entity> <spec> | <spec> --dependency <dep>...
cr dependency unset [-y] [--dry-run] [--json] <entity> <spec> | <spec> --dependency <key>...
```

`entity` is `component`, `release`, or `target` for `delete`/`list`, and also
`artifact` for `info`.

`channel` is a separate command, not part of the `component`/`release`/
`target`/`artifact` hierarchy: a channel is a named pointer (e.g. `stable`,
`beta`, `dev`) that a component's `set` action points at one of its already-
uploaded versions. Channel names are global (shared across components); the
pointer itself is per-component. `channel` takes positional arguments, not
flags, and always starts with an explicit action (`set`, `unset`, `list`,
`info`, or `delete`) — there is no spec-shape inference like `delete`/
`list`/`info` use for the hierarchy commands. See [`channel`](#channel)
below.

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

Versions are `MAJOR.MINOR.PATCH[-prerelease][+build]` (other common formats
such as `1.08` or `122.0.6261.111` are normalized); a version with
unparseable trailing text, for example `9.1-custom.1+local` (use
`9.1.0-custom.1+local`), is rejected rather than truncated. The build is part
of a release's identity but is ignored when ordering versions: `1.0.0+a` and
`1.0.0+b` are separate releases that compare equal, and `1.0.0` (no build) is a
third one. `upload` and `channel set` match the build exactly. In a lookup spec
(`delete`/`list`/`info`/`dependency`) a version without a build matches every
build and is rejected as ambiguous (exit `15`) when several exist; a version
with a build matches only that build.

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

Channel examples:

```
cr channel set stable app:1.4.0
cr channel info stable app
cr channel list app
cr channel list
cr channel unset stable app
cr channel delete stable -y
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

Bounds are inclusive and compared as full versions: `<=7.2` means `<=7.2.0`, so `7.2.1` is excluded (use e.g. `<=7.2.99` to cap at the 7.2.x line). Omitting a lower or upper clause leaves that side unbounded. `any` and an omitted flag mean no stability restriction; `stable` requires a stable release at that clause. `<` and `>` exclusive bounds are not supported. Numeric constraints use `>=`, `<=`, or `=`; string constraints use `=` only.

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
cr info [--json] [--resolve <os>/<arch>[#<constraint>...]] <entity> <spec> | <spec>
```

`entity` only needs to be given explicitly when it can't be inferred from
`spec`'s shape (a bare numeric id, or a value with exactly one `/` and none
of `:`/`@`) — see the shape rules above. `cr list --all component` lists
every component; `--all` is only supported for entity `component`. `list
release` and `list target` always require a spec.

`--force` is required when deleting a component that other targets still
depend on. Without it the admin rejects the delete and lists the dependents.
`-y/--yes` only skips the local confirmation prompt.

`info target --resolve` additionally resolves the target's full dependency tree
for a concrete runtime environment. Its value is
`<os>/<arch>[#<constraint>...]`; both platform values are required and each
constraint must use an exact `=value` clause, for example:

```
cr info target app:1.4.0@windows/amd64 \
  --resolve windows/amd64#windows_version_major:=11
```

The target's dependency declarations are always shown. With `--resolve`, the
output also lists every resolved target in the recursive dependency tree,
including unresolved nodes and conflicting target selections. Conflicts are
resolved the way the API resolves them: the versions it would serve are
marked `(picked)`, and versions of a component whose conflict cannot be
resolved are marked `(conflict)`. With `--json`, each entry carries `picked` and `conflict`
booleans.

## `channel`

```
cr channel set <channel> <component>:<version>
cr channel unset <channel> <component>
cr channel list [<component>] [--json]
cr channel info <channel> [<component>] [--json]
cr channel delete <channel> [-y/--yes]
```

`channel` always takes an explicit action (`set`, `unset`, `list`, `info`,
or `delete`) as its first argument; there is no spec-shape inference like
`delete`/`list`/`info` use for the component/release/target hierarchy.
Arguments are positional, not flags.

* `set <channel> <component>:<version>` points that component's named
  channel at that version (which must already be uploaded). Creates the
  channel name if it doesn't exist yet; repoints it if it does.
* `unset <channel> <component>` removes only that component's pointer — the
  channel name itself is left alone even if this was its last pointer,
  since other components may still use it.
* `list [<component>]` takes an optional component. With none, lists every
  channel name known to the registry. With one, lists that component's
  `(channel, version)` pointers.
* `info <channel> [<component>]` requires the channel; the component is
  optional. With none, shows the channel name plus how many components have
  a pointer under it. With one, shows that component's specific pointer
  (the version it resolves to).
* `delete <channel>` deletes the channel and every component's pointer for
  it in one step (a cascade at the database level, not a loop of `unset`
  calls). Prompts for confirmation (`[y/N]`) unless `-y/--yes` is given,
  same as the hierarchy `delete` command.

`list`/`info` print human-readable text by default; `--json` selects
machine-readable output, same as `list`/`info` for the hierarchy commands.

---

## `dependency`

```
cr dependency set [-y] [--dry-run] [--no-add] [--json] <entity> <spec> | <spec> --dependency <dep>...
cr dependency unset [-y] [--dry-run] [--json] <entity> <spec> | <spec> --dependency <key>...
```

Changes the declared dependencies of targets that are already uploaded, so
a compatibility cap (for example `ffmpeg<=7.2` on an existing release) needs
no re-upload. Dependencies are stored per target and are not covered by any
hash or signature; the API reads them live, so an edit applies to the next
request.

`entity` is `component`, `release`, or `target`, inferred from `spec` exactly
as for `delete`/`info`. A `target` spec edits that one target; a `release`
spec edits every target of the release; a `component` spec edits every
target of every release of the component. Scopes that span several targets
ask for confirmation (`[y/N]`) before connecting unless `-y/--yes` or
`--dry-run` is given. An ambiguous target spec is rejected with the
candidate ids, as for `info`.

An edge is identified by `(component, os, arch, #constraint set)`.

* `set --dependency <dep>` takes the `upload --dependency` grammar. Every
  stored edge with the same identity is replaced as a whole: the given
  clauses become the stored bounds exactly, and omitted sides become
  unbounded (to cap `ffmpeg:>=7.0.0`, give `ffmpeg:>=7.0.0,<=7.2`). A target
  with no edge of that identity gains one, unless `--no-add` is given, in
  which case that target is skipped.
* `unset --dependency <key>` takes only the identity,
  `[<os>[/<arch>]@]<component>[#<constraint>...]`, and removes the matching
  edges; version clauses are rejected. Targets without a match are skipped.
* If no selected target had an edge to replace/remove (for `unset`, or for
  `set --no-add`), the command fails with exit code `14` so typos are not
  silent. `set` fails with exit code `11` when a dependency component does
  not exist in the registry.
* The whole selection is edited in one transaction: all targets change or
  none do. `--dry-run` performs the edit, prints the result and rolls it
  back.

Output lists each touched target with one line per edge (`+` added, `~`
replaced, `-` removed, `=` unchanged, `.` skipped) and a summary line;
`--json` prints the same data.

```
cr dependency set app:0.2.9-dev.26.alpha.3 --dependency 'ffmpeg:>=7.0.0,<=7.2'
cr dependency set app:1.0.0 --dry-run --no-add --dependency 'ffmpeg:<=7.2'
cr dependency unset app:1.0.0@windows/amd64 --dependency windows@plugin#windows_version_major:>=10
```

# Configuration Object

Every command JSON includes a tagged `"command"` field (`upload`, `delete`,
`list`, `info`, `channel`, or `dependency`). Untagged payloads are rejected.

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

`channel` payloads carry a tagged `"command": "channel"` plus an `"action"`
field (`set`, `unset`, `list`, `info`, or `delete`), `"component"`
(nullable, omitted for `delete`), `"channel"` (present for
`set`/`unset`/`info`/`delete`, omitted for `list`), `"version"` (`set`
only), and `"json"` (`list`/`info` only):

```json
{
  "command": "channel",
  "action": "set",
  "channel": "stable",
  "component": "app",
  "version": "1.4.0"
}
```

```json
{
  "command": "channel",
  "action": "list",
  "component": "app",
  "json": true
}
```

```json
{
  "command": "channel",
  "action": "delete",
  "channel": "stable"
}
```

`delete` deletes the channel and every component's pointer for it — the
server relies on `ON DELETE CASCADE` from `channel` to `channel_release`
rather than looping over components itself. It does not accept
`component` or `version`.

`dependency` payloads carry `"command": "dependency"`, an `"action"` (`set`
or `unset`), the selector fields of `delete`/`info` (`entity`, and `id` or
`component`, `version`, `os`, `arch`, `constraints`), a `"dependencies"` list,
`"dry_run"`, `"json"`, and (`set` only) `"no_add"`. For `set` each entry has
the upload dependency shape; for `unset` entries hold the identity only
(`component`, optional `os`/`arch`/`constraints`):

```json
{
  "command": "dependency",
  "action": "set",
  "entity": "release",
  "component": "app",
  "version": "0.2.9-dev.26.alpha.3",
  "dependencies": [
    {"component": "ffmpeg", "min": "7.0.0", "max": "7.2"}
  ],
  "dry_run": false,
  "json": false,
  "no_add": false
}
```

The CLI does not validate the channel name's format or that the version
exists — those are server-side checks, same as for the other commands.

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

`delete`, `list`, `info`, `channel`, and `dependency` send only the
length-prefixed JSON config, then close stdin. Admin stdout for those commands is forwarded to the CLI stdout.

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
ssh <host> /opt/cr/admin/entrypoint.sh
```

The protocol stream is piped to **stdin** of the remote process.

Implementation example:

```python
subprocess.Popen(
    ["ssh", host, "/opt/cr/admin/entrypoint.sh"],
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
path = "/opt/cr/admin/entrypoint.sh"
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

`delete` and `channel delete` confirmation is local and is not suppressed by
`-q`.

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
