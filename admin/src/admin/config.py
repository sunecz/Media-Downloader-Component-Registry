import msgspec

from admin.errors import ValidationError
from admin.validate import (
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


class _RawUploadConfig(msgspec.Struct, frozen=True):
    component: str
    version: str
    target: TargetConfig
    base_install_path: str = ""
    filename: str = ""
    dependencies: list[DependencyConfig] = []


class UploadConfig(msgspec.Struct, frozen=True):
    component: str
    version: str
    canonical_version: str
    target: TargetConfig
    base_install_path: str = ""
    filename: str = ""
    dependencies: list[DependencyConfig] = []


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


def parse_config(raw_bytes: bytes) -> UploadConfig:
    try:
        raw = msgspec.json.decode(raw_bytes, type=_RawUploadConfig)
        _validate_constraints(raw.target.constraints)
        dependencies = _validate_dependencies(raw.dependencies)
        canonical_version = format_version(validate_version(raw.version))
        return UploadConfig(
            component=raw.component,
            version=raw.version,
            canonical_version=canonical_version,
            target=raw.target,
            base_install_path=raw.base_install_path,
            filename=raw.filename,
            dependencies=dependencies,
        )
    except msgspec.ValidationError as exc:
        raise ValidationError("Invalid config payload") from exc
    except msgspec.DecodeError as exc:
        raise ValidationError("Malformed JSON in config payload") from exc
