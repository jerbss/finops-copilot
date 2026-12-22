"""track inbox processing

Revision ID: 0003
Revises: 0002

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema. Existing events become pending."""
    op.add_column(
        "inbox_events",
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
    )
    op.add_column("inbox_events", sa.Column("outcome", sa.Text(), nullable=True))
    op.add_column("inbox_events", sa.Column("detail", sa.Text(), nullable=True))
    op.add_column(
        "inbox_events", sa.Column("claim_token", postgresql.UUID(), nullable=True)
    )
    for column in ("claimed_until", "processed_at"):
        op.add_column(
            "inbox_events",
            sa.Column(column, sa.DateTime(timezone=True), nullable=True),
        )
    op.create_check_constraint(
        "inbox_status_known",
        "inbox_events",
        "status IN ('pending', 'processed', 'needs_review')",
    )
    op.create_check_constraint(
        "inbox_outcome_matches_status",
        "inbox_events",
        "(status = 'processed') = (outcome IS NOT NULL)"
        " AND (outcome IS NULL OR outcome IN ('inserted', 'duplicate'))",
    )
    op.create_index(
        "ix_inbox_events_pending",
        "inbox_events",
        ["received_at", "event_id"],
        unique=False,
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    """Downgrade schema. Processing history is discarded."""
    op.drop_index(
        "ix_inbox_events_pending",
        table_name="inbox_events",
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.drop_constraint("inbox_outcome_matches_status", "inbox_events", type_="check")
    op.drop_constraint("inbox_status_known", "inbox_events", type_="check")
    for column in (
        "processed_at",
        "claimed_until",
        "claim_token",
        "detail",
        "outcome",
        "status",
    ):
        op.drop_column("inbox_events", column)
