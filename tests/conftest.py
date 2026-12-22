"""Shared PostgreSQL fixtures. Each test receives a private, migrated schema."""

from collections.abc import Callable, Iterator
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import ledger

MigrationConfig = Callable[[sa.Connection], Config]


def _migration_config(conn: sa.Connection) -> Config:
    config = Config("alembic.ini")
    config.attributes["connection"] = conn
    return config


@pytest.fixture
def migration_config() -> MigrationConfig:
    return _migration_config


@pytest.fixture
def db() -> Iterator[sa.Engine]:
    schema = f"test_{uuid4().hex}"
    admin = ledger.database()
    with admin.begin() as conn:
        conn.execute(sa.schema.CreateSchema(schema))
    engine = sa.create_engine(
        admin.url,
        connect_args={"options": f"-csearch_path={schema}", "connect_timeout": 5},
    )
    try:
        with engine.begin() as conn:
            assert conn.scalar(sa.text("SELECT current_schema()")) == schema
            command.upgrade(_migration_config(conn), "head")
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(sa.schema.DropSchema(schema, cascade=True))
        admin.dispose()
