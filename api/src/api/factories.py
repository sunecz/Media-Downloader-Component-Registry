from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from api import schemas
from api.exceptions import ValidationException
from core.resolver import Env


class OS(StrEnum):
    WINDOWS = "windows"
    LINUX = "linux"
    MACOS = "macos"


class Arch(StrEnum):
    AMD64 = "amd64"
    ARM64 = "arm64"


class ConstraintType(StrEnum):
    INT = "int"
    STR = "str"


type ConstraintTarget = OS | tuple[OS, Arch]
type ConstraintRequirement = bool | set[ConstraintTarget]


@dataclass(slots=True, frozen=True)
class Constraint:
    kind: str
    type: ConstraintType
    requirement: ConstraintRequirement = False


KNOWN_CONSTRAINTS: list[Constraint] = [
    Constraint(
        kind="windows_version_major",
        type=ConstraintType.INT,
        requirement={OS.WINDOWS},
    ),
]


class SatisfactionResult(StrEnum):
    UNSET = "UNSET"
    TRUE = "TRUE"
    FALSE = "FALSE"
    NOT_REQUIRED = "NOT_REQUIRED"


def _is_satisfied_constraint_target(
    target_descriptor: schemas.TargetDescriptor,
    target: ConstraintTarget,
) -> bool:
    match target:
        case OS(o):
            return o == target_descriptor.os
        case OS(o), Arch(a):
            return o == target_descriptor.os and a == target_descriptor.arch


class RuntimeConstraint:
    constraint: Constraint

    def __init__(self, constraint: Constraint) -> None:
        self.constraint = constraint

    def _is_satisfied_requirement(
        self,
        value: Any,
        target_descriptor: schemas.TargetDescriptor,
    ) -> bool | None:
        match (requirement := self.constraint.requirement):
            case True:
                return value is not None
            case set():
                has_any_match = any(
                    _is_satisfied_constraint_target(target_descriptor, req)
                    for req in requirement
                )

                if not has_any_match:
                    return None  # Constraint not required

                return value is not None
            case _:
                return None  # Constraint not required

    def _is_satisfied_type(self, value: Any) -> bool:
        match self.type:
            case ConstraintType.INT:
                return isinstance(value, int)
            case ConstraintType.STR:
                return isinstance(value, str)

    def is_satisfied(
        self,
        target_descriptor: schemas.TargetDescriptor,
        target_constraints_descriptor: schemas.TargetConstraintsDescriptor,
    ) -> SatisfactionResult:
        value = getattr(target_constraints_descriptor, self.kind, None)
        requirement_is_satisfied = self._is_satisfied_requirement(
            value,
            target_descriptor,
        )

        if requirement_is_satisfied is None:
            if value is None:
                return SatisfactionResult.UNSET

            return SatisfactionResult.NOT_REQUIRED

        if not requirement_is_satisfied:
            return SatisfactionResult.FALSE

        type_is_satisfied = self._is_satisfied_type(value)

        if not type_is_satisfied:
            return SatisfactionResult.FALSE

        return SatisfactionResult.TRUE

    @property
    def kind(self) -> str:
        return self.constraint.kind

    @property
    def type(self) -> ConstraintType:
        return self.constraint.type

    def get_value(
        self,
        target_constraints_descriptor: schemas.TargetConstraintsDescriptor,
    ) -> int | str:
        return getattr(target_constraints_descriptor, self.kind)


def _build_constraints(
    known_constraints: list[Constraint],
) -> dict[str, RuntimeConstraint]:
    return {
        constraint.kind: RuntimeConstraint(constraint)
        for constraint in known_constraints
    }


CONSTRAINTS = _build_constraints(KNOWN_CONSTRAINTS)


def _validate_constraints(
    target_descriptor: schemas.TargetDescriptor,
    target_constraints_descriptor: schemas.TargetConstraintsDescriptor,
) -> dict[str, int | str]:
    constraints: dict[str, int | str] = {}

    for name, constraint in CONSTRAINTS.items():
        satisfaction_result = constraint.is_satisfied(
            target_descriptor,
            target_constraints_descriptor,
        )

        if satisfaction_result == SatisfactionResult.UNSET:
            continue

        if satisfaction_result == SatisfactionResult.FALSE:
            raise ValidationException(f"Constraint `{name}` is not satisfied")

        value = constraint.get_value(target_constraints_descriptor)
        constraints[name] = value

    return constraints


def create_env(
    target_descriptor: schemas.TargetDescriptor,
    target_constraints_descriptor: schemas.TargetConstraintsDescriptor,
) -> Env:
    constraints: dict[str, int | str] = _validate_constraints(
        target_descriptor,
        target_constraints_descriptor,
    )

    return Env(
        os=target_descriptor.os,
        arch=target_descriptor.arch,
        constraints=constraints,
    )
