"""Run migrations on local PostgreSQL or an isolated test connection."""

from alembic import context
from sqlalchemy import Connection

import policy_index  # noqa: F401  registers its table on the shared metadata
from ledger import database, metadata


def migrate(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=metadata)
    with context.begin_transaction():
        context.run_migrations()


provided = context.config.attributes.get("connection")
if provided is not None:
    migrate(provided)
else:
    with database().connect() as connection:
        migrate(connection)
