"""add invoice context

Revision ID: 0007
Revises: 0006

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema. Existing invoices keep an unknown due date."""
    op.add_column("invoices", sa.Column("due_date", sa.Date(), nullable=True))
    op.create_table(
        "customer_contacts",
        sa.Column("contact_id", sa.Text(), nullable=False),
        sa.Column("invoice_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("sent_on", sa.Date(), nullable=False),
        sa.CheckConstraint("contact_id ~ '^CON-[0-9]+$'", name="contact_id_format"),
        sa.CheckConstraint(
            "kind IN ('reminder', 'formal_notice')", name="contact_kind_known"
        ),
        sa.CheckConstraint(
            "channel IN ('email', 'phone')", name="contact_channel_known"
        ),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.invoice_id"]),
        sa.PrimaryKeyConstraint("contact_id"),
    )
    op.create_index(
        op.f("ix_customer_contacts_invoice_id"), "customer_contacts", ["invoice_id"]
    )
    op.create_table(
        "invoice_disputes",
        sa.Column("dispute_id", sa.Text(), nullable=False),
        sa.Column("invoice_id", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("opened_on", sa.Date(), nullable=False),
        sa.Column("closed_on", sa.Date(), nullable=True),
        sa.CheckConstraint("dispute_id ~ '^DIS-[0-9]+$'", name="dispute_id_format"),
        sa.CheckConstraint(
            "closed_on IS NULL OR closed_on >= opened_on",
            name="dispute_interval_ordered",
        ),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.invoice_id"]),
        sa.PrimaryKeyConstraint("dispute_id"),
    )
    op.create_index(
        "ix_invoice_disputes_open",
        "invoice_disputes",
        ["invoice_id"],
        unique=True,
        postgresql_where=sa.text("closed_on IS NULL"),
    )


def downgrade() -> None:
    """Downgrade schema. Discards due dates, contacts and disputes."""
    op.drop_table("invoice_disputes")
    op.drop_table("customer_contacts")
    op.drop_column("invoices", "due_date")
