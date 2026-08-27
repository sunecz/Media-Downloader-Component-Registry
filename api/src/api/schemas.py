import msgspec

from core.version import VersionInfo


class Model(msgspec.Struct, omit_defaults=True):
    pass


class ReleaseDescriptor(Model):
    min_version: VersionInfo | None = None
    max_version: VersionInfo | None = None


class TargetDescriptor(Model):
    os: str
    arch: str


class TargetConstraintsDescriptor(Model):
    windows_version_major: int | None


class Component(Model):
    name: str


class Artifact(Model):
    component: str
    version: str
    url: str
    install_path: str
    digest: str
    encoding: str
    size: int
    encoded_size: int
    executable: bool


class TargetConstraint(Model):
    kind: str
    min: int | None = None
    max: int | None = None
    value: str | None = None


class Target(Model):
    release_version: str
    os: str | None = None
    arch: str | None = None
    constraints: list[TargetConstraint] | None = None
