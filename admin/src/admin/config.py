import msgspec
from typing import Literal

from admin.errors import ValidationError
from admin.validate import (
    validate_channel_name,
    validate_component_name,
    validate_version,
    version_sort_key,
)
from core.version import VersionInfo, format_version


class ConstraintConfigBase(msgspec.Struct, frozen=True):
    name: str


class StrConstraintConfig(
    ConstraintConfigBase,
    frozen=True,
    tag="str",
    forbid_unknown_fields=True,
):
    value: str


class RangeConstraintConfig(
    ConstraintConfigBase,
    frozen=True,
    tag="range",
    forbid_unknown_fields=True,
):
    min: int | None
    max: int | None


type ConstraintConfig = StrConstraintConfig | RangeConstraintConfig


class DependencyConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    component: str
    version: str | None = None
    require_stable: bool | None = None
    min: str | None = None
    max: str | None = None
    min_require_stable: bool | None = None
    max_require_stable: bool | None = None
    os: str | None = None
    arch: str | None = None
    constraints: list[ConstraintConfig] = []

    @property
    def is_range(self) -> bool:
        return (
            self.min is not None
            or self.max is not None
            or self.min_require_stable is not None
            or self.max_require_stable is not None
        )


class TargetConfig(msgspec.Struct, frozen=True):
    os: str | None = None
    arch: str | None = None
    constraints: list[ConstraintConfig] = []


class ResolveEnvironmentConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    os: str
    arch: str
    constraints: list[ConstraintConfig] = []


class _RawUploadCommand(msgspec.Struct, frozen=True, tag="upload", tag_field="command"):
    component: str
    version: str
    target: TargetConfig
    base_install_path: str = ""
    filename: str = ""
    dependencies: list[DependencyConfig] = []


class UploadCommand(msgspec.Struct, frozen=True, tag="upload", tag_field="command"):
    component: str
    version: str
    canonical_version: str
    target: TargetConfig
    base_install_path: str = ""
    filename: str = ""
    dependencies: list[DependencyConfig] = []


class DeleteCommand(msgspec.Struct, frozen=True, tag="delete", tag_field="command"):
    entity: Literal["component", "release", "target"]
    id: int | None = None
    component: str | None = None
    version: str | None = None
    os: str | None = None
    arch: str | None = None
    constraints: list[ConstraintConfig] = []
    force: bool = False


class ListCommand(msgspec.Struct, frozen=True, tag="list", tag_field="command"):
    entity: Literal["component", "release", "target"]
    id: int | None = None
    component: str | None = None
    version: str | None = None
    os: str | None = None
    arch: str | None = None
    constraints: list[ConstraintConfig] = []
    json: bool = False


class InfoCommand(msgspec.Struct, frozen=True, tag="info", tag_field="command"):
    entity: Literal["component", "release", "target", "artifact"]
    id: int | None = None
    component: str | None = None
    version: str | None = None
    os: str | None = None
    arch: str | None = None
    constraints: list[ConstraintConfig] = []
    storage_path: str | None = None
    json: bool = False
    resolve: ResolveEnvironmentConfig | None = None


class ChannelCommand(msgspec.Struct, frozen=True, tag="channel", tag_field="command"):
    action: Literal["set", "unset", "list", "info", "delete"]
    component: str | None = None
    channel: str | None = None
    version: str | None = None
    json: bool = False


class DependencyCommand(
    msgspec.Struct, frozen=True, tag="dependency", tag_field="command"
):
    """`dependencies` are full edges for `set`, identity-only for `unset`."""

    action: Literal["set", "unset"]
    entity: Literal["component", "release", "target"]
    id: int | None = None
    component: str | None = None
    version: str | None = None
    os: str | None = None
    arch: str | None = None
    constraints: list[ConstraintConfig] = []
    dependencies: list[DependencyConfig] = []
    dry_run: bool = False
    no_add: bool = False
    json: bool = False


type QueryCommand = DeleteCommand | ListCommand | InfoCommand | DependencyCommand
type Command = (
    UploadCommand
    | DeleteCommand
    | ListCommand
    | InfoCommand
    | ChannelCommand
    | DependencyCommand
)
type _WireCommand = (
    _RawUploadCommand
    | DeleteCommand
    | ListCommand
    | InfoCommand
    | ChannelCommand
    | DependencyCommand
)

type ConstraintKey = tuple[str, int | None, int | None, str | None]
type DependencyIdentity = tuple[
    str, str | None, str | None, frozenset[ConstraintKey]
]


def constraint_key(
    kind: str,
    min: int | None,
    max: int | None,
    value: str | None,
) -> ConstraintKey:
    """Comparable key of one constraint, from config or a stored row."""
    return (kind, min, max, value)


def dependency_identity(dep: DependencyConfig) -> DependencyIdentity:
    """Edge identity: component, scope and constraint set (not the bounds)."""
    keys: set[ConstraintKey] = set()
    for constraint in dep.constraints:
        match constraint:
            case StrConstraintConfig(name=name, value=value):
                keys.add(constraint_key(name, None, None, value))
            case RangeConstraintConfig(name=name, min=min, max=max):
                keys.add(constraint_key(name, min, max, None))
    return (dep.component, dep.os, dep.arch, frozenset(keys))


def _validate_constraints(
    constraints: list[ConstraintConfig],
    path: str = "target.constraints",
) -> None:
    seen_kinds: set[str] = set()

    for i, constraint in enumerate(constraints):
        name = constraint.name.strip()

        if not name:
            raise ValidationError(f"{path}[{i}]: name is empty")

        if name in seen_kinds:
            raise ValidationError(
                f"Duplicate constraint kind {name!r}; at most one row per kind."
            )

        seen_kinds.add(name)

        if isinstance(constraint, StrConstraintConfig):
            if constraint.value == "":
                raise ValidationError(
                    f"{path}[{i}] ({name!r}): value must not be empty"
                )


def _as_stable_flag(value: bool | None) -> bool | None:
    return True if value is True else None


def _bound_version(value: str | None, label: str) -> VersionInfo | None:
    if value is None:
        return None
    if value.strip() == "":
        raise ValidationError(f"{label} must not be empty")
    try:
        return validate_version(value)
    except ValidationError as exc:
        raise ValidationError(f"{label}: {exc}") from exc


def _validate_dependencies(
    dependencies: list[DependencyConfig],
) -> list[DependencyConfig]:
    validated: list[DependencyConfig] = []

    for i, dep in enumerate(dependencies):
        prefix = f"dependencies[{i}]"
        try:
            validate_component_name(dep.component)
        except ValidationError as exc:
            raise ValidationError(f"{prefix}: {exc}") from exc

        _validate_constraints(dep.constraints, f"{prefix}.constraints")

        is_range = dep.is_range
        if dep.version is not None and is_range:
            raise ValidationError(
                f"{prefix}: version cannot be combined with min/max bounds"
            )
        if dep.require_stable is not None and is_range:
            raise ValidationError(
                f"{prefix}: require_stable cannot be combined with min/max bounds; "
                "use min_require_stable / max_require_stable"
            )

        if is_range:
            min_version = _bound_version(dep.min, f"{prefix}.min")
            max_version = _bound_version(dep.max, f"{prefix}.max")
            if (
                min_version is not None
                and max_version is not None
                and version_sort_key(min_version) > version_sort_key(max_version)
            ):
                raise ValidationError(
                    f"{prefix}: min {dep.min!r} is greater than max {dep.max!r}"
                )
        elif dep.version is not None:
            _bound_version(dep.version, f"{prefix}.version")

        validated.append(
            DependencyConfig(
                component=dep.component,
                version=dep.version,
                require_stable=_as_stable_flag(dep.require_stable),
                min=dep.min,
                max=dep.max,
                min_require_stable=_as_stable_flag(dep.min_require_stable),
                max_require_stable=_as_stable_flag(dep.max_require_stable),
                os=dep.os,
                arch=dep.arch,
                constraints=dep.constraints,
            )
        )

    return validated


def _validate_dependency_command(cmd: DependencyCommand) -> DependencyCommand:
    """Check the edge list of a `dependency` command."""
    if not cmd.dependencies:
        raise ValidationError(
            f"dependency {cmd.action} requires at least one dependency"
        )
    if cmd.action == "unset" and cmd.no_add:
        raise ValidationError("--no-add is only valid for dependency set")

    dependencies = _validate_dependencies(cmd.dependencies)

    if cmd.action == "unset":
        for i, dep in enumerate(dependencies):
            if (
                dep.version is not None
                or dep.require_stable is not None
                or dep.is_range
            ):
                raise ValidationError(
                    f"dependencies[{i}]: dependency unset takes only the edge "
                    "identity (component, scope, constraints), not version "
                    "clauses"
                )

    seen: set[DependencyIdentity] = set()
    for i, dep in enumerate(dependencies):
        identity = dependency_identity(dep)
        if identity in seen:
            raise ValidationError(
                f"dependencies[{i}]: duplicate edge for {dep.component!r} "
                "with the same scope and constraints"
            )
        seen.add(identity)

    return msgspec.structs.replace(cmd, dependencies=dependencies)


def _validate_command(cmd: QueryCommand) -> Command:
    """Check that `cmd` carries exactly the identifying fields for `cmd.entity`."""
    has_id = cmd.id is not None
    has_component = cmd.component is not None
    has_version = cmd.version is not None
    has_storage = getattr(cmd, "storage_path", None) is not None
    has_constraints = bool(cmd.constraints)
    has_os = cmd.os is not None
    has_arch = cmd.arch is not None
    resolve = cmd.resolve if isinstance(cmd, InfoCommand) else None

    if isinstance(cmd, DeleteCommand) and cmd.force and cmd.entity != "component":
        raise ValidationError(
            "--force is only valid when deleting a component"
        )
    if resolve is not None:
        if cmd.entity != "target":
            raise ValidationError("--resolve is only valid for target info")
        _validate_constraints(resolve.constraints, "resolve.constraints")

    if has_version:
        assert cmd.version is not None
        validate_version(cmd.version)

    if has_constraints:
        _validate_constraints(cmd.constraints, "constraints")

    if has_id:
        extras = [
            name
            for name, present in (
                ("component", has_component),
                ("version", has_version),
                ("os", has_os),
                ("arch", has_arch),
                ("storage_path", has_storage),
                ("constraints", has_constraints),
            )
            if present
        ]
        if extras:
            raise ValidationError(
                f"id lookup cannot be combined with {", ".join(extras)}"
            )
        return cmd

    match cmd.entity:
        case "component":
            if not has_component:
                if (
                    isinstance(cmd, ListCommand)
                    and not has_version
                    and not has_storage
                    and not has_constraints
                    and not has_os
                    and not has_arch
                ):
                    return cmd
                raise ValidationError(
                    "component lookup requires a component name or id"
                )
            if has_version or has_storage or has_constraints or has_os or has_arch:
                raise ValidationError(
                    "component lookup accepts only a component name or id"
                )
        case "release":
            if not has_component or not has_version:
                raise ValidationError(
                    "release lookup requires component and version, or id"
                )
            if has_storage or has_constraints or has_os or has_arch:
                raise ValidationError(
                    "release lookup does not accept platform, constraints, "
                    "or storage_path"
                )
        case "target":
            if not has_component or not has_version:
                raise ValidationError(
                    "target lookup requires component and version, or id"
                )
            if has_storage:
                raise ValidationError(
                    "target lookup does not accept storage_path"
                )
        case "artifact":
            if not has_storage:
                raise ValidationError(
                    "artifact lookup requires a storage_path or id"
                )
            if (
                has_component
                or has_version
                or has_constraints
                or has_os
                or has_arch
            ):
                raise ValidationError(
                    "artifact lookup accepts only a storage_path or id"
                )

    return cmd


def _validate_channel_command(cmd: ChannelCommand) -> ChannelCommand:
    """Check that `cmd` carries exactly the identifying fields for `cmd.action`."""
    match cmd.action:
        case "set":
            if cmd.component is None or cmd.channel is None or cmd.version is None:
                raise ValidationError(
                    "channel set requires component, channel, and version"
                )
            validate_component_name(cmd.component)
            validate_channel_name(cmd.channel)
            validate_version(cmd.version)
        case "unset":
            if cmd.component is None or cmd.channel is None:
                raise ValidationError(
                    "channel unset requires component and channel"
                )
            if cmd.version is not None:
                raise ValidationError("channel unset does not accept version")
            validate_component_name(cmd.component)
            validate_channel_name(cmd.channel)
        case "info":
            if cmd.channel is None:
                raise ValidationError("channel info requires channel")
            if cmd.version is not None:
                raise ValidationError("channel info does not accept version")
            validate_channel_name(cmd.channel)
            if cmd.component is not None:
                validate_component_name(cmd.component)
        case "list":
            if cmd.version is not None:
                raise ValidationError("channel list does not accept version")
            if cmd.channel is not None:
                raise ValidationError(
                    "channel list does not accept channel; use info to look "
                    "up a single channel"
                )
            if cmd.component is not None:
                validate_component_name(cmd.component)
        case "delete":
            if cmd.channel is None:
                raise ValidationError("channel delete requires channel")
            if cmd.component is not None:
                raise ValidationError(
                    "channel delete does not accept component; it deletes the "
                    "channel and every component's pointer for it"
                )
            if cmd.version is not None:
                raise ValidationError("channel delete does not accept version")
            validate_channel_name(cmd.channel)
    return cmd


def _validate_upload_command(raw: _RawUploadCommand) -> UploadCommand:
    _validate_constraints(raw.target.constraints)
    dependencies = _validate_dependencies(raw.dependencies)
    canonical_version = format_version(validate_version(raw.version))
    return UploadCommand(
        component=raw.component,
        version=raw.version,
        canonical_version=canonical_version,
        target=raw.target,
        base_install_path=raw.base_install_path,
        filename=raw.filename,
        dependencies=dependencies,
    )


def parse_command(raw_bytes: bytes) -> Command:
    try:
        raw = msgspec.json.decode(raw_bytes, type=_WireCommand)
    except msgspec.ValidationError as exc:
        raise ValidationError("Invalid config payload") from exc
    except msgspec.DecodeError as exc:
        raise ValidationError("Malformed JSON in config payload") from exc

    match raw:
        case _RawUploadCommand():
            return _validate_upload_command(raw)
        case ChannelCommand():
            return _validate_channel_command(raw)
        case DependencyCommand():
            _validate_command(raw)
            return _validate_dependency_command(raw)
        case _:
            return _validate_command(raw)
