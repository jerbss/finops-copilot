"""add borrowed access

Revision ID: 0010
Revises: 0009

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0010"
down_revision: str | Sequence[str] | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "access_tokens", sa.Column("parent_id", sa.BigInteger(), nullable=True)
    )
    op.create_foreign_key(
        "access_tokens_parent_id_fkey",
        "access_tokens",
        "access_tokens",
        ["parent_id"],
        ["token_id"],
    )


def downgrade() -> None:
    """Downgrade schema. Borrowed tokens would outlive their owner, so end them."""
    op.execute(
        "UPDATE access_tokens SET revoked_at = now()"
        " WHERE parent_id IS NOT NULL AND revoked_at IS NULL"
    )
    op.drop_constraint(
        "access_tokens_parent_id_fkey", "access_tokens", type_="foreignkey"
    )
    op.drop_column("access_tokens", "parent_id")
