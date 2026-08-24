"""Shared fixtures for live-Postgres resolver tests."""

import os
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

_REPO_ROOT = Path(__file__).resolve().parents[1]


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-perf",
        action="store_true",
        default=False,
        help="Also run tests marked @pytest.mark.perf (slow: bulk-inserts "
        "hundreds of thousands of synthetic rows to catch resolver query "
        "plan regressions). Skipped by default. Add -s too to also see "
        "their progress/timing logging as it happens.",
    )
    parser.addoption(
        "--perf-stat",
        action="store_true",
        default=False,
        help="After each @pytest.mark.perf regression check, run warmed-up "
        "timing loops and print aggregate statistics (informational only). "
        "Requires --run-perf and -s/--capture=no so the stats are visible.",
    )


def pytest_configure(config: pytest.Config) -> None:
    if not config.getoption("--perf-stat"):
        return
    if not config.getoption("--run-perf"):
        raise pytest.UsageError("--perf-stat requires --run-perf")
    if config.getoption("capture") != "no":
        raise pytest.UsageError("--perf-stat requires -s/--capture=no")


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    if config.getoption("--run-perf"):
        return
    skip_perf = pytest.mark.skip(reason="needs --run-perf to run")
    for item in items:
        if "perf" in item.keywords:
            item.add_marker(skip_perf)


def _normalize_psycopg_url(url: str) -> str:
    """Rewrite container URLs to the psycopg (v3) SQLAlchemy dialect."""
    url = url.replace("postgresql+psycopg2://", "postgresql+psycopg://")
    url = url.replace("postgresql://", "postgresql+psycopg://")
    return url


def _run_migrations(database_url: str) -> None:
    """Apply Alembic migrations to the given database."""
    config = Config(str(_REPO_ROOT / "alembic.ini"))
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = database_url
    try:
        command.upgrade(config, "head")
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous


def _postgres_container_cls() -> type[Any]:
    try:
        from testcontainers.community.postgres import PostgresContainer
        return PostgresContainer
    except ImportError:
        pass
    try:
        from testcontainers.postgres import PostgresContainer
        return PostgresContainer
    except ImportError as exc:
        pytest.fail(f"testcontainers is not installed: {exc}")


@pytest.fixture(scope="session")
def pg_engine() -> Generator[Engine, None, None]:
    """Start a throwaway Postgres via testcontainers; migrate schema once."""
    PostgresContainer = _postgres_container_cls()

    try:
        from docker.errors import DockerException
    except ImportError:
        DockerException = OSError  # type: ignore[misc, assignment]

    try:
        with PostgresContainer("postgres:18-alpine") as postgres:
            url = postgres.get_connection_url()
            _run_migrations(url)
            engine = create_engine(_normalize_psycopg_url(url))
            try:
                yield engine
            finally:
                engine.dispose()
    except DockerException as exc:
        pytest.fail(f"Docker not available: {exc}")
    except Exception as exc:
        msg = str(exc).lower()
        if (
            "docker" in msg
            or "connection refused" in msg
            or "file not found" in msg
            or "cannot connect" in msg
            or type(exc).__module__.startswith("docker")
        ):
            pytest.fail(f"Docker not available: {exc}")
        raise


@pytest.fixture
def db_session(pg_engine: Engine) -> Generator[Session, None, None]:
    """Function-scoped session bound to an external transaction that rolls back."""
    connection = pg_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection)
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()
