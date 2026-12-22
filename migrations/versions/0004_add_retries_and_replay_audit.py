"""add retries and replay audit

Revision ID: 0004
Revises: 0003

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATUSES = "status IN ('pending', 'processed', 'needs_review'{})"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "inbox_events",
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "inbox_events",
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("inbox_events", sa.Column("last_error", sa.Text(), nullable=True))
    op.drop_constraint("inbox_status_known", "inbox_events", type_="check")
    op.create_check_constraint(
        "inbox_status_known", "inbox_events", STATUSES.format(", 'dead'")
    )
    op.create_check_constraint(
        "inbox_attempts_non_negative", "inbox_events", "attempts >= 0"
    )
    op.create_table(
        "inbox_replays",
        sa.Column(
            "replay_id", sa.BigInteger(), sa.Identity(always=False), nullable=False
        ),
        sa.Column("event_id", sa.Text(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("previous_status", sa.Text(), nullable=False),
        sa.Column("previous_attempts", sa.Integer(), nullable=False),
        sa.Column("previous_detail", sa.Text(), nullable=True),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "decision IN ('requeued', 'refused_unauthorized', 'refused_status')",
            name="replay_decision_known",
        ),
        sa.CheckConstraint(
            "length(btrim(reason)) BETWEEN 3 AND 500", name="replay_reason_length"
        ),
        sa.ForeignKeyConstraint(["event_id"], ["inbox_events.event_id"]),
        sa.PrimaryKeyConstraint("replay_id"),
    )
    op.create_index(
        op.f("ix_inbox_replays_event_id"), "inbox_replays", ["event_id"], unique=False
    )
    op.execute(
        """
        CREATE FUNCTION inbox_replays_append_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'inbox_replays is append-only';
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER inbox_replays_append_only
        BEFORE UPDATE OR DELETE ON inbox_replays
        FOR EACH ROW EXECUTE FUNCTION inbox_replays_append_only()
        """
    )


def downgrade() -> None:
    """Downgrade schema. Discards the replay audit and dead-lettered state."""
    op.execute("DROP TRIGGER inbox_replays_append_only ON inbox_replays")
    op.execute("DROP FUNCTION inbox_replays_append_only()")
    op.drop_index(op.f("ix_inbox_replays_event_id"), table_name="inbox_replays")
    op.drop_table("inbox_replays")
    op.execute("UPDATE inbox_events SET status = 'needs_review' WHERE status = 'dead'")
    op.drop_constraint("inbox_attempts_non_negative", "inbox_events", type_="check")
    op.drop_constraint("inbox_status_known", "inbox_events", type_="check")
    op.create_check_constraint(
        "inbox_status_known", "inbox_events", STATUSES.format("")
    )
    for column in ("last_error", "next_attempt_at", "attempts"):
        op.drop_column("inbox_events", column)
