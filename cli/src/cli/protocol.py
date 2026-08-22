"""
Framed protocol: 8-byte big-endian length, JSON config, then tar stream.
"""

import argparse
import json
import struct
from typing import Any

from cli.args import (
    ExactDependencyArg,
    RangeConstraintArg,
    RangeDependencyArg,
    StrConstraintArg,
)


def _constraint_config(
    constraint: RangeConstraintArg | StrConstraintArg,
) -> dict[str, Any]:
    """Convert a parsed constraint to its protocol representation."""
    match constraint:
        case StrConstraintArg(name=name, value=value):
            return {"type": "str", "name": name, "value": value}
        case RangeConstraintArg(name=name, min=min, max=max):
            return {"type": "range", "name": name, "min": min, "max": max}


def build_config(args: argparse.Namespace) -> dict[str, Any]:
    """Build the JSON configuration object from parsed args."""
    constraints = [_constraint_config(c) for c in args.constraint]

    dependencies: list[dict[str, Any]] = []
    for dep in args.dependency:
        row: dict[str, Any] = {}
        match dep:
            case ExactDependencyArg(
                component=component,
                version=version,
                require_stable=require_stable,
            ):
                row["component"] = component
                if version is not None or require_stable is not None:
                    row["version"] = version
                if require_stable is not None:
                    row["require_stable"] = require_stable
            case RangeDependencyArg(
                component=component,
                min=min,
                max=max,
                min_require_stable=min_require_stable,
                max_require_stable=max_require_stable,
            ):
                row["component"] = component
                unbounded = (
                    min is None
                    and max is None
                    and min_require_stable is None
                    and max_require_stable is None
                )
                if not unbounded:
                    row["min"] = min
                    row["max"] = max
                    if min_require_stable is not None:
                        row["min_require_stable"] = min_require_stable
                    if max_require_stable is not None:
                        row["max_require_stable"] = max_require_stable
            case _:
                raise TypeError(f"unexpected dependency type: {type(dep)!r}")

        if dep.os is not None or dep.arch is not None:
            row["os"] = dep.os
            row["arch"] = dep.arch
        if dep.constraints:
            row["constraints"] = [
                _constraint_config(constraint)
                for constraint in dep.constraints
            ]
        dependencies.append(row)

    return {
        "component": args.component,
        "version": args.version,
        "target": {
            "os": args.target_os,
            "arch": args.target_arch,
            "constraints": constraints,
        },
        "base_install_path": args.base_install_path,
        "filename": args.filename,
        "dependencies": dependencies,
    }


def frame_header_and_config(config: dict[str, Any]) -> bytes:
    """Return the protocol header (8-byte length) plus JSON config bytes."""
    config_bytes = json.dumps(config).encode("utf-8")
    header = struct.pack(">Q", len(config_bytes))
    return header + config_bytes
