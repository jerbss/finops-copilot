"""Run migrations on local PostgreSQL or an isolated test connection."""

from alembic import context
from sqlalchemy import Connection

# These modules register their tables on the shared metadata.
import access  # noqa: F401
import approvals  # noqa: F401
import policy_index  # noqa: F401
from ledger import database, metadata


def include_name(name: str | None, kind: str, parents: object) -> bool:
    """LangGraph creates and migrates its own checkpoint tables."""
    return not (kind == "table" and (name or "").startswith("checkpoint"))


def migrate(connection: Connection) -> None:
    context.configure(
        connection=connection, target_metadata=metadata, include_name=include_name
    )
    with context.begin_transaction():
        context.run_migrations()


provided = context.config.attributes.get("connection")
if provided is not None:
    migrate(provided)
else:
    with database().connect() as connection:
        migrate(connection)
