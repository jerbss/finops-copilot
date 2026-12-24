"""add approved actions

Revision ID: 0009
Revises: 0008

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema. Existing tokens become agent tokens, which cannot approve."""
    op.add_column(
        "access_tokens",
        sa.Column("kind", sa.Text(), server_default="agent", nullable=False),
    )
    op.alter_column("access_tokens", "kind", server_default=None)
    op.create_check_constraint(
        "token_kind_known", "access_tokens", "kind IN ('person', 'agent')"
    )
    op.create_table(
        "action_requests",
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("arguments", postgresql.JSONB(), nullable=False),
        sa.Column("arguments_hash", sa.Text(), nullable=False),
        sa.Column("requested_by", sa.Text(), nullable=False),
        sa.Column("requested_token", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_by", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "action IN ('create_ticket', 'replay_event')", name="request_action_known"
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'denied', 'executed')",
            name="request_status_known",
        ),
        sa.CheckConstraint(
            "(status = 'pending') = (decided_by IS NULL)", name="request_decision_named"
        ),
        sa.ForeignKeyConstraint(["requested_token"], ["access_tokens.token_id"]),
        sa.PrimaryKeyConstraint("request_id"),
    )
    op.create_table(
        "tickets",
        sa.Column(
            "ticket_number", sa.BigInteger(), sa.Identity(always=False), nullable=False
        ),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("invoice_id", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("approved_by", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.invoice_id"]),
        sa.ForeignKeyConstraint(["request_id"], ["action_requests.request_id"]),
        sa.PrimaryKeyConstraint("ticket_number"),
        sa.UniqueConstraint("request_id", name="ticket_per_request"),
    )
    op.create_index(op.f("ix_tickets_invoice_id"), "tickets", ["invoice_id"])
    op.create_table(
        "action_audit",
        sa.Column(
            "audit_id", sa.BigInteger(), sa.Identity(always=False), nullable=False
        ),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("event", sa.Text(), nullable=False),
        sa.Column("arguments_hash", sa.Text(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "event IN ('proposed', 'approved', 'denied', 'executed', 'refused')",
            name="audit_event_known",
        ),
        sa.PrimaryKeyConstraint("audit_id"),
    )
    op.create_index(op.f("ix_action_audit_request_id"), "action_audit", ["request_id"])
    op.execute(
        """
        CREATE FUNCTION action_audit_append_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'action_audit is append-only';
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER action_audit_append_only
        BEFORE UPDATE OR DELETE ON action_audit
        FOR EACH ROW EXECUTE FUNCTION action_audit_append_only()
        """
    )


def downgrade() -> None:
    """Downgrade schema. Discards tickets, requests and their audit."""
    op.drop_table("action_audit")
    op.execute("DROP FUNCTION action_audit_append_only()")
    op.drop_table("tickets")
    op.drop_table("action_requests")
    op.drop_constraint("token_kind_known", "access_tokens", type_="check")
    op.drop_column("access_tokens", "kind")
