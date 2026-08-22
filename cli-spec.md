# Component Registry CLI Wrapper - Implementation Specification

## Purpose

Implement a **thin CLI wrapper** that uploads component files to a remote Component Registry server via **SSH**.

The CLI **does not contain domain logic**. It only:

* parses CLI arguments
* normalizes input files
* constructs a protocol stream
* sends the stream to the remote admin executor via SSH

All validation and processing happens **server-side**.

---

# Architecture

```
CLI (local)
   │
   │ normalize inputs
   ▼
[protocol stream]
   │
   ▼
ssh <server> /opt/cr/admin/entrypoint.py
   │
   ▼
Admin executor (server)
```

The CLI **only sends a framed stream** to the server.

---

# CLI Responsibilities

The CLI must:

1. Parse command-line arguments.
2. Build a **JSON configuration object**.
3. Normalize file inputs into a **tar stream**.
4. Create a **framed protocol stream**:

   ```
   [8 byte big-endian length][json config][tar stream]
   ```
5. Open an **SSH subprocess** and pipe the stream to it.

The CLI **must not** perform:

* database access
* version validation
* dependency resolution
* compression decisions
* schema validation

Those belong to the server.

---

# Command Interface

Main command:

```
cr upload [OPTIONS] <inputs...>
```

Inputs may be:

* files
* directories
* tar archives

Example:

```
cr upload \
  --component ffmpeg \
  --version 7.1.1 \
  --os windows \
  --arch amd64 \
  ./build
```

Another example:

```
cr upload \
  --component app \
  --version 1.4.0 \
  ./bin/app ./lib
```

---

# CLI Arguments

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

The optional scope prefix `[<os>[/<arch>]@]` scopes a dependency edge to a platform. `windows@component` means Windows with any architecture; `windows/x64@component` pins both OS and arch. Omitting the prefix leaves the edge unconditional.

Inputs:

```
<inputs...>
```

Each input can be:

* file
* directory
* archive

---

# Configuration Object

The CLI constructs a JSON object:

```json
{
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

The CLI **does not validate** the semantic meaning of version strings.

---

# Protocol Format

The CLI sends a **single stream** over SSH.

```
STREAM
────────────────────────────
uint64_be json_length
json config bytes
tar stream
────────────────────────────
```

### Header

* 8-byte unsigned big-endian integer
* length of the JSON configuration

Example in Python:

```python
struct.pack(">Q", len(config_bytes))
```

---

# File Normalization

All inputs must be converted to a **single tar stream**.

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

---

# Security Constraints

The CLI must ensure paths added to the tar stream are safe:

Reject:

```
absolute paths
paths containing ".."
```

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
