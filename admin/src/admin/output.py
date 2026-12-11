import json
from dataclasses import asdict
from typing import Any, Literal

from admin.channel import (
    ChannelDeleteSummary,
    ChannelInfo,
    ChannelInfoResult,
    ChannelListItem,
    ChannelListResult,
    ComponentChannelInfo,
    ComponentChannelListItem,
)
from admin.delete import DeleteSummary
from admin.dependency import DependencyResult, EdgeChange
from admin.format import format_constraint_fields
from admin.query import (
    ArtifactInfo,
    ArtifactListItem,
    ComponentInfo,
    ComponentListItem,
    ConstraintInfo,
    DependencyInfo,
    InfoResult,
    ListResult,
    ReleaseInfo,
    ReleaseListItem,
    ResolvedTreeItem,
    TargetInfo,
    TargetListItem,
)
from admin.storage import platform_path_segment


def format_constraint_info(constraint: ConstraintInfo) -> str:
    return format_constraint_fields(
        constraint.kind,
        min=constraint.min,
        max=constraint.max,
        value=constraint.value,
    )


def _platform(os: str | None, arch: str | None) -> str:
    return f"{platform_path_segment(os)}/{platform_path_segment(arch)}"


def _constraints_text(constraints: tuple[ConstraintInfo, ...]) -> str:
    if not constraints:
        return ""
    return " ".join(format_constraint_info(c) for c in constraints)


def _dependency_text(dependency: DependencyInfo) -> list[str]:
    return [f"  {dependency.spec}"]


def _resolved_target_text(item: ResolvedTreeItem) -> str:
    text = (
        f"  {item.target.spec}" if item.target is not None
        else f"  {item.component}:unresolved"
    )
    if item.picked:
        return f"{text} (picked)"
    if item.conflict:
        return f"{text} (conflict)"
    return text


def render_text(result: ListResult | InfoResult) -> str:
    match result:
        case list() as items:
            match result:
                case []:
                    return ""
                case list([ComponentListItem(), *_]) as items:
                    return "\n".join(f"{item.id}  {item.name}" for item in items)
                case list([ReleaseListItem(), *_]) as items:
                    return "\n".join(f"{item.id}  {item.version}" for item in items)
                case list([TargetListItem(), *_]) as items:
                    lines: list[str] = []
                    for item in items:
                        line = f"{item.id}  {_platform(item.os, item.arch)}"
                        extra = _constraints_text(item.constraints)
                        if extra:
                            line = f"{line}  {extra}"
                        lines.append(line)
                    return "\n".join(lines)
                case list([ArtifactListItem(), *_]) as items:
                    return "\n".join(f"{item.id}  {item.storage_path}" for item in items)
                case _:
                    raise ValueError(f"unexpected list type: {type(result)!r}")
        case ComponentInfo():
            return (
                f"id: {result.id}\n"
                f"name: {result.name}\n"
                f"release_count: {result.release_count}"
            )
        case ReleaseInfo():
            return (
                f"id: {result.id}\n"
                f"version: {result.version}\n"
                f"target_count: {result.target_count}"
            )
        case TargetInfo():
            constraints = _constraints_text(result.constraints) or "(none)"
            lines = [
                f"id: {result.id}\n"
                f"component: {result.component}\n"
                f"version: {result.version}\n"
                f"os: {result.os if result.os is not None else "any"}\n"
                f"arch: {result.arch if result.arch is not None else "any"}\n"
                f"constraints: {constraints}\n"
                f"artifact_count: {result.artifact_count}"
            ]
            if result.dependencies:
                lines.append("dependencies:")
                for dependency in result.dependencies:
                    lines.extend(_dependency_text(dependency))
            else:
                lines.append("dependencies: (none)")
            if result.resolved_targets:
                lines.append("resolved_targets:")
                lines.extend(_resolved_target_text(item) for item in result.resolved_targets)
            return "\n".join(lines)
        case ArtifactInfo():
            return (
                f"id: {result.id}\n"
                f"target_id: {result.target_id}\n"
                f"target: {result.target}\n"
                f"storage_path: {result.storage_path}\n"
                f"install_path: {result.install_path}\n"
                f"url: {result.url}\n"
                f"hash_alg: {result.hash_alg}\n"
                f"hash_hex: {result.hash_hex}\n"
                f"size_bytes: {result.size_bytes}\n"
                f"encoded_size_bytes: {result.encoded_size_bytes}\n"
                f"encoding: {result.encoding}\n"
                f"is_executable: {str(result.is_executable).lower()}"
            )


def render_channel_text(result: ChannelListResult | ChannelInfoResult) -> str:
    match result:
        case list() as items:
            match result:
                case []:
                    return ""
                case list([ChannelListItem(), *_]) as items:
                    return "\n".join(f"{item.id}  {item.name}" for item in items)
                case list([ComponentChannelListItem(), *_]) as items:
                    return "\n".join(
                        f"{item.channel}  {item.version}" for item in items
                    )
                case _:
                    raise ValueError(f"unexpected list type: {type(result)!r}")
        case ChannelInfo():
            return (
                f"id: {result.id}\n"
                f"name: {result.name}\n"
                f"component_count: {result.component_count}"
            )
        case ComponentChannelInfo():
            return (
                f"channel: {result.channel}\n"
                f"component: {result.component}\n"
                f"version: {result.version}\n"
                f"release_id: {result.release_id}"
            )


def render_channel_confirmation(
    action: Literal["set", "unset"],
    info: ComponentChannelInfo,
) -> str:
    if action == "set":
        return f"{info.component} channel {info.channel!r} -> {info.version}"
    return f"{info.component} channel {info.channel!r} unset (was {info.version})"


def render_channel_delete_text(summary: ChannelDeleteSummary) -> str:
    return f"deleted channel {summary.name!r} (pointers={summary.pointers})"


def _edge_change_lines(change: EdgeChange) -> list[str]:
    match change.kind:
        case "added":
            return [f"  + {change.after}"]
        case "replaced":
            return [f"  ~ {" ; ".join(change.before)} -> {change.after}"]
        case "unchanged":
            return [f"  = {change.after}"]
        case "removed":
            return [f"  - {spec}" for spec in change.before]
        case "skipped":
            return [f"  . {change.component} (no matching edge, skipped)"]


def render_dependency_text(result: DependencyResult) -> str:
    lines: list[str] = []
    for target in result.targets:
        lines.append(f"{target.target} (id {target.target_id})")
        for change in target.changes:
            lines.extend(_edge_change_lines(change))

    summary = (
        f"{len(result.targets)} target(s): {result.added} added, "
        f"{result.replaced} replaced, {result.removed} removed, "
        f"{result.unchanged} unchanged, {result.skipped} skipped"
    )
    if result.dry_run:
        summary = f"{summary} [dry run: nothing written]"
    lines.append(summary)
    return "\n".join(lines)


def _json_ready(
    result: ListResult
    | InfoResult
    | ChannelListResult
    | ChannelInfoResult
    | ChannelDeleteSummary
    | DependencyResult,
) -> Any:
    if isinstance(result, list):
        return [asdict(item) for item in result]
    return asdict(result)


def render_json(
    result: ListResult
    | InfoResult
    | ChannelListResult
    | ChannelInfoResult
    | ChannelDeleteSummary
    | DependencyResult,
) -> str:
    return json.dumps(_json_ready(result), indent=2)


def render_delete_text(summary: DeleteSummary) -> str:
    parts = (
        f"deleted {summary.entity} {summary.label} "
        f"(releases={summary.releases}, targets={summary.targets}, "
        f"artifacts={summary.artifacts}"
    )
    if summary.dependents:
        parts = f"{parts}, dependents={summary.dependents}"
    return f"{parts})"
