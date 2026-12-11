"""
Framed protocol: 8-byte big-endian length, JSON config, then tar stream.
"""

import argparse
import json
import struct
from typing import Any

from cli.args import (
    ConstraintArg,
    DependencyArg,
    EntityIdSpec,
    EntityKeySpec,
    ExactDependencyArg,
    RangeConstraintArg,
    RangeDependencyArg,
    ResolveEnvironmentArg,
    StoragePathSpec,
    StrConstraintArg,
)


def _constraint_config(constraint: ConstraintArg) -> dict[str, Any]:
    """Convert a parsed constraint to its protocol representation."""
    match constraint:
        case StrConstraintArg(name=name, value=value):
            return {"type": "str", "name": name, "value": value}
        case RangeConstraintArg(name=name, min=min, max=max):
            return {"type": "range", "name": name, "min": min, "max": max}


def _dependency_config(dep: DependencyArg) -> dict[str, Any]:
    """Convert a parsed dependency to its protocol representation."""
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

    if dep.os is not None or dep.arch is not None:
        row["os"] = dep.os
        row["arch"] = dep.arch
    if dep.constraints:
        row["constraints"] = [
            _constraint_config(constraint)
            for constraint in dep.constraints
        ]
    return row


def build_upload_config(args: argparse.Namespace) -> dict[str, Any]:
    """Build the JSON configuration object for `cr upload`."""
    constraints = [_constraint_config(c) for c in args.constraint]

    dependencies = [_dependency_config(dep) for dep in args.dependency]

    return {
        "command": "upload",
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


def _spec_fields(args: argparse.Namespace) -> dict[str, Any]:
    """Translate a parsed entity/artifact spec into protocol fields."""
    spec = args.spec
    if spec is None:
        return {}
    match spec:
        case EntityIdSpec(id=id):
            return {"id": id}
        case EntityKeySpec(
            component=component,
            version=version,
            platform=platform,
            constraints=constraints,
        ):
            fields: dict[str, Any] = {"component": component}
            if version is not None:
                fields["version"] = version
            if args.entity == "target":
                assert platform is not None
                os, arch = platform
                fields["os"] = os
                fields["arch"] = arch
                if constraints:
                    fields["constraints"] = [
                        _constraint_config(constraint)
                        for constraint in constraints
                    ]
            return fields
        case StoragePathSpec(path=path):
            return {"storage_path": path}
        case _:
            raise TypeError(f"unexpected spec type: {type(spec)!r}")


def _query_config(
    command: str,
    args: argparse.Namespace,
    *,
    include_json: bool = False,
) -> dict[str, Any]:
    config: dict[str, Any] = {
        "command": command,
        "entity": args.entity,
        **_spec_fields(args),
    }
    if include_json:
        config["json"] = args.json
    resolve = getattr(args, "resolve", None)
    if isinstance(resolve, ResolveEnvironmentArg):
        config["resolve"] = {
            "os": resolve.os,
            "arch": resolve.arch,
            "constraints": [
                _constraint_config(constraint)
                for constraint in resolve.constraints
            ],
        }
    if command == "delete":
        config["force"] = bool(getattr(args, "force", False))
    return config


def build_delete_config(args: argparse.Namespace) -> dict[str, Any]:
    """Build the JSON configuration object for `cr delete`."""
    return _query_config("delete", args)


def build_list_config(args: argparse.Namespace) -> dict[str, Any]:
    """Build the JSON configuration object for `cr list`."""
    return _query_config("list", args, include_json=True)


def build_info_config(args: argparse.Namespace) -> dict[str, Any]:
    """Build the JSON configuration object for `cr info`."""
    return _query_config("info", args, include_json=True)


def build_dependency_config(args: argparse.Namespace) -> dict[str, Any]:
    """Build the JSON configuration object for `cr dependency <action>`."""
    config: dict[str, Any] = {
        "command": "dependency",
        "action": args.dependency_action,
        "entity": args.entity,
        **_spec_fields(args),
        "dependencies": [_dependency_config(dep) for dep in args.dependency],
        "dry_run": args.dry_run,
        "json": args.json,
    }
    if args.dependency_action == "set":
        config["no_add"] = args.no_add
    return config


def build_channel_config(args: argparse.Namespace) -> dict[str, Any]:
    """Build the JSON configuration object for `cr channel <action>`."""
    config: dict[str, Any] = {
        "command": "channel",
        "action": args.channel_action,
    }
    match args.channel_action:
        case "set":
            config["channel"] = args.channel
            config["component"] = args.target.component
            config["version"] = args.target.version
        case "unset":
            config["channel"] = args.channel
            config["component"] = args.component
        case "list":
            config["component"] = args.component
            config["json"] = args.json
        case "info":
            config["channel"] = args.channel
            config["component"] = args.component
            config["json"] = args.json
        case "delete":
            config["channel"] = args.channel
        case _:
            raise ValueError(f"unexpected channel action: {args.channel_action!r}")
    return config


def frame_header_and_config(config: dict[str, Any]) -> bytes:
    """Return the protocol header (8-byte length) plus JSON config bytes."""
    config_bytes = json.dumps(config).encode("utf-8")
    header = struct.pack(">Q", len(config_bytes))
    return header + config_bytes
