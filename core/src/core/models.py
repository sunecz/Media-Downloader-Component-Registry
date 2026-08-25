from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from core.db import BaseModel


class Component(BaseModel):
    __tablename__ = "component"

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
    )
    name: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    releases: Mapped[list["Release"]] = relationship(
        back_populates="component",
    )

    __table_args__ = (
        UniqueConstraint("name"),
    )


class Release(BaseModel):
    __tablename__ = "release"

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
    )

    component_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("component.id", ondelete="CASCADE"),
        nullable=False,
    )

    original: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    major: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )
    minor: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )
    patch: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    extra: Mapped[list[int]] = mapped_column(
        ARRAY(Integer),
        nullable=False,
        server_default="{}",
    )

    prerelease: Mapped[list[str] | None] = mapped_column(
        ARRAY(Text),
        nullable=True,
    )

    build: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    component: Mapped["Component"] = relationship(
        back_populates="releases",
    )
    targets: Mapped[list["Target"]] = relationship(
        back_populates="release",
    )

    __table_args__ = (
        UniqueConstraint("component_id", "original"),
        # Redundant with the `id` PK on its own, but required so
        # ChannelRelease's composite FK can reference (component_id, id):
        # Postgres requires the referenced columns to be backed by a
        # unique constraint.
        UniqueConstraint("component_id", "id"),
        Index(
            "ix_release_semver",
            "component_id",
            text("major DESC"),
            text("minor DESC"),
            text("patch DESC"),
            text("extra DESC"),
            text("(prerelease IS NULL) DESC"),
            text("prerelease DESC"),
        ),
        Index(
            "ix_release_semver_stable",
            "component_id",
            text("major DESC"),
            text("minor DESC"),
            text("patch DESC"),
            postgresql_where=text("prerelease IS NULL"),
        ),
    )


class Target(BaseModel):
    __tablename__ = "target"

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
    )

    release_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("release.id", ondelete="CASCADE"),
        nullable=False,
    )

    os: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    arch: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    release: Mapped["Release"] = relationship(
        back_populates="targets",
    )
    constraints: Mapped[list["TargetConstraint"]] = relationship(
        back_populates="target",
    )
    artifacts: Mapped[list["Artifact"]] = relationship(
        back_populates="target",
    )
    dependencies: Mapped[list["TargetDependency"]] = relationship(
        back_populates="target",
    )

    __table_args__ = (
        Index("ix_target_release_platform", "release_id", "os", "arch"),
    )


class TargetConstraint(BaseModel):
    __tablename__ = "target_constraint"

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
    )

    target_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("target.id", ondelete="CASCADE"),
        nullable=False,
    )

    kind: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    min_int: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
    )
    max_int: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
    )

    value_str: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    target: Mapped["Target"] = relationship(
        back_populates="constraints",
    )

    __table_args__ = (
        UniqueConstraint("target_id", "kind"),
        Index("ix_target_constraint_target_kind", "target_id", "kind"),
        CheckConstraint(
            "(value_str IS NOT NULL AND min_int IS NULL AND max_int IS NULL) "
            "OR value_str IS NULL"
        ),
    )


class TargetDependency(BaseModel):
    __tablename__ = "target_dependency"

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
    )

    target_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("target.id", ondelete="CASCADE"),
        nullable=False,
    )

    component_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("component.id", ondelete="CASCADE"),
        nullable=False,
    )

    os: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    arch: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    min_major: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    min_minor: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    min_patch: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    min_extra: Mapped[list[int] | None] = mapped_column(
        ARRAY(Integer),
        nullable=True,
    )
    min_prerelease: Mapped[list[str] | None] = mapped_column(
        ARRAY(Text),
        nullable=True,
    )
    min_require_stable: Mapped[bool | None] = mapped_column(
        Boolean,
        nullable=True,
    )

    max_major: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    max_minor: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    max_patch: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    max_extra: Mapped[list[int] | None] = mapped_column(
        ARRAY(Integer),
        nullable=True,
    )
    max_prerelease: Mapped[list[str] | None] = mapped_column(
        ARRAY(Text),
        nullable=True,
    )
    max_require_stable: Mapped[bool | None] = mapped_column(
        Boolean,
        nullable=True,
    )

    target: Mapped["Target"] = relationship(
        back_populates="dependencies",
    )
    constraints: Mapped[list["TargetDependencyConstraint"]] = relationship(
        back_populates="target_dependency",
    )

    __table_args__ = (
        Index(
            "ix_target_dependency_target",
            "target_id",
            "component_id",
        ),
    )


class TargetDependencyConstraint(BaseModel):
    __tablename__ = "target_dependency_constraint"

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
    )

    target_dependency_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("target_dependency.id", ondelete="CASCADE"),
        nullable=False,
    )

    kind: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    min_int: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
    )
    max_int: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
    )

    value_str: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    target_dependency: Mapped["TargetDependency"] = relationship(
        back_populates="constraints",
    )

    __table_args__ = (
        UniqueConstraint("target_dependency_id", "kind"),
        Index(
            "ix_target_dependency_constraint_dep_kind",
            "target_dependency_id",
            "kind",
        ),
        CheckConstraint(
            "(value_str IS NOT NULL AND min_int IS NULL AND max_int IS NULL) "
            "OR value_str IS NULL"
        ),
    )


class Artifact(BaseModel):
    __tablename__ = "artifact"

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
    )

    target_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("target.id", ondelete="CASCADE"),
        nullable=False,
    )

    storage_path: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )
    install_path: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )
    url: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    hash_alg: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )
    hash_hex: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    size_bytes: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
    )
    encoded_size_bytes: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
    )
    encoding: Mapped[str] = mapped_column(
        Text,
        server_default="identity",
    )
    is_executable: Mapped[bool] = mapped_column(
        nullable=False,
        server_default=text("false"),
    )

    target: Mapped["Target"] = relationship(
        back_populates="artifacts",
    )

    __table_args__ = (
        UniqueConstraint("target_id", "storage_path"),
        Index("ix_artifact_target", "target_id"),
    )


class Channel(BaseModel):
    """A globally-named release channel (e.g. stable, beta, dev)."""
    __tablename__ = "channel"

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
    )
    name: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint("name"),
    )


class ChannelRelease(BaseModel):
    """One channel's pointer to a specific release, scoped per component."""
    __tablename__ = "channel_release"

    channel_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("channel.id", ondelete="CASCADE"),
        primary_key=True,
    )
    component_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
    )
    release_id: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["component_id", "release_id"],
            ["release.component_id", "release.id"],
            ondelete="CASCADE",
        ),
        Index(
            "ix_channel_release_component_release",
            "component_id",
            "release_id",
        ),
    )
