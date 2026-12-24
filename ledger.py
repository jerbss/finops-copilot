"""PostgreSQL ledger for the simulated ERP."""

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import sqlalchemy as sa
from dotenv import load_dotenv
from sqlalchemy.dialects.postgresql import JSONB, UUID, insert

from erp_client import Payment

metadata = sa.MetaData()
# Extensions are database-wide. Keeping them in their own schema means dropping a
# test or demo schema cannot remove a type that other schemas depend on.
EXTENSION_SCHEMA = "extensions"


def database(schema: str = "public") -> sa.Engine:
    """Connect to one schema of the local database, plus shared extensions."""
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", schema):
        raise ValueError("Invalid schema name")
    load_dotenv(Path(__file__).with_name(".env"))
    password = os.getenv("FINOPS_DB_PASSWORD")
    if not password:
        raise RuntimeError("Set FINOPS_DB_PASSWORD before using the ledger")
    url = sa.URL.create(
        "postgresql+psycopg",
        username="finops",
        password=password,
        host="127.0.0.1",
        port=55432,
        database="finops",
    )
    search_path = f"-csearch_path={schema},{EXTENSION_SCHEMA}"
    return sa.create_engine(
        url, connect_args={"connect_timeout": 5, "options": search_path}
    )


customers = sa.Table(
    "customers",
    metadata,
    sa.Column("customer_id", sa.Text, primary_key=True),
    sa.Column("name", sa.Text, nullable=False),
    sa.CheckConstraint("customer_id ~ '^CUS-[0-9]+$'", name="customer_id_format"),
)

invoices = sa.Table(
    "invoices",
    metadata,
    sa.Column("invoice_id", sa.Text, primary_key=True),
    sa.Column("customer_id", sa.ForeignKey("customers.customer_id"), nullable=False),
    sa.Column("total_minor", sa.BigInteger, nullable=False),
    sa.Column("currency", sa.Text, nullable=False),
    # Null means unknown, for invoices recorded before due dates existed.
    sa.Column("due_date", sa.Date),
    sa.CheckConstraint("invoice_id ~ '^INV-[0-9]+$'", name="invoice_id_format"),
    sa.CheckConstraint("total_minor > 0", name="invoice_positive"),
    sa.CheckConstraint("currency = 'BRL'", name="invoice_brl"),
)

payments = sa.Table(
    "payments",
    metadata,
    sa.Column("payment_id", sa.Text, primary_key=True),
    sa.Column(
        "invoice_id", sa.ForeignKey("invoices.invoice_id"), nullable=False, index=True
    ),
    sa.Column("amount_minor", sa.BigInteger, nullable=False),
    sa.Column("currency", sa.Text, nullable=False),
    sa.Column(
        "imported_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    ),
    sa.CheckConstraint("payment_id ~ '^PAY-[0-9]+$'", name="payment_id_format"),
    sa.CheckConstraint("amount_minor > 0", name="payment_positive"),
    sa.CheckConstraint("currency = 'BRL'", name="payment_brl"),
)

# What was sent to the customer about an invoice, entered by analysts.
customer_contacts = sa.Table(
    "customer_contacts",
    metadata,
    sa.Column("contact_id", sa.Text, primary_key=True),
    sa.Column(
        "invoice_id", sa.ForeignKey("invoices.invoice_id"), nullable=False, index=True
    ),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("channel", sa.Text, nullable=False),
    sa.Column("sent_on", sa.Date, nullable=False),
    sa.CheckConstraint("contact_id ~ '^CON-[0-9]+$'", name="contact_id_format"),
    sa.CheckConstraint(
        "kind IN ('reminder', 'formal_notice')", name="contact_kind_known"
    ),
    sa.CheckConstraint("channel IN ('email', 'phone')", name="contact_channel_known"),
)

invoice_disputes = sa.Table(
    "invoice_disputes",
    metadata,
    sa.Column("dispute_id", sa.Text, primary_key=True),
    sa.Column("invoice_id", sa.ForeignKey("invoices.invoice_id"), nullable=False),
    sa.Column("reason", sa.Text, nullable=False),
    sa.Column("opened_on", sa.Date, nullable=False),
    sa.Column("closed_on", sa.Date),
    sa.CheckConstraint("dispute_id ~ '^DIS-[0-9]+$'", name="dispute_id_format"),
    sa.CheckConstraint(
        "closed_on IS NULL OR closed_on >= opened_on", name="dispute_interval_ordered"
    ),
    sa.Index(
        "ix_invoice_disputes_open",
        "invoice_id",
        unique=True,
        postgresql_where=sa.text("closed_on IS NULL"),
    ),
)

# One row per delivered notification. Receipt is separate from applying the
# payment: two events may describe the same payment_id (ADR 0001).
inbox_events = sa.Table(
    "inbox_events",
    metadata,
    sa.Column("event_id", sa.Text, primary_key=True),
    sa.Column("event_type", sa.Text, nullable=False),
    sa.Column("payment_id", sa.Text, nullable=False, index=True),
    sa.Column("payload", JSONB, nullable=False),
    sa.Column(
        "received_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    ),
    sa.CheckConstraint("event_id ~ '^EVT-[0-9]+$'", name="inbox_event_id_format"),
    sa.CheckConstraint(
        "event_type = 'payment.received.v1'", name="inbox_event_type_supported"
    ),
    # Processing state, written by the worker (ADR 0004).
    sa.Column("status", sa.Text, nullable=False, server_default="pending"),
    sa.Column("outcome", sa.Text),
    sa.Column("detail", sa.Text),
    sa.Column("claim_token", UUID(as_uuid=True)),
    sa.Column("claimed_until", sa.DateTime(timezone=True)),
    sa.Column("processed_at", sa.DateTime(timezone=True)),
    # Retry state (ADR 0005). attempts counts claims, including crashed ones.
    sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
    sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
    sa.Column("last_error", sa.Text),
    sa.CheckConstraint("payment_id ~ '^PAY-[0-9]+$'", name="inbox_payment_id_format"),
    sa.CheckConstraint(
        "status IN ('pending', 'processed', 'needs_review', 'dead')",
        name="inbox_status_known",
    ),
    sa.CheckConstraint("attempts >= 0", name="inbox_attempts_non_negative"),
    sa.CheckConstraint(
        "(status = 'processed') = (outcome IS NOT NULL)"
        " AND (outcome IS NULL OR outcome IN ('inserted', 'duplicate'))",
        name="inbox_outcome_matches_status",
    ),
    sa.Index(
        "ix_inbox_events_pending",
        "received_at",
        "event_id",
        postgresql_where=sa.text("status = 'pending'"),
    ),
)


# Append-only record of every manual replay request, granted or refused.
inbox_replays = sa.Table(
    "inbox_replays",
    metadata,
    sa.Column("replay_id", sa.BigInteger, sa.Identity(), primary_key=True),
    sa.Column(
        "event_id", sa.ForeignKey("inbox_events.event_id"), nullable=False, index=True
    ),
    sa.Column("actor", sa.Text, nullable=False),
    sa.Column("reason", sa.Text, nullable=False),
    sa.Column("decision", sa.Text, nullable=False),
    sa.Column("previous_status", sa.Text, nullable=False),
    sa.Column("previous_attempts", sa.Integer, nullable=False),
    sa.Column("previous_detail", sa.Text),
    sa.Column(
        "requested_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    ),
    sa.CheckConstraint(
        "decision IN ('requeued', 'refused_unauthorized', 'refused_status')",
        name="replay_decision_known",
    ),
    sa.CheckConstraint(
        "length(btrim(reason)) BETWEEN 3 AND 500", name="replay_reason_length"
    ),
)


# One row per reconciliation scan, so operators can see when the ledger was last
# compared with the ERP and what the comparison found.
reconciliation_runs = sa.Table(
    "reconciliation_runs",
    metadata,
    sa.Column("run_id", sa.BigInteger, sa.Identity(), primary_key=True),
    sa.Column(
        "started_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    ),
    sa.Column("finished_at", sa.DateTime(timezone=True)),
    sa.Column("status", sa.Text, nullable=False, server_default="running"),
    *(
        sa.Column(name, sa.Integer, nullable=False, server_default="0")
        for name in ("scanned", "inserted", "duplicate", "conflict", "rejected")
    ),
    sa.Column("unknown_to_erp", sa.Integer),
    sa.Column("error", sa.Text),
    sa.CheckConstraint(
        "status IN ('running', 'completed', 'failed')", name="reconciliation_status"
    ),
)


# Synthetic invoices matching the ERP simulator. INV-1099 is deliberately absent
# so reconciliation can show a payment for an invoice FinOps does not know.
DEMO_INVOICES = {"INV-1042": 12500, "INV-1043": 30000, "INV-1044": 8000}


def seed_demo(conn: sa.Connection) -> None:
    """Provision synthetic invoices without changing existing records."""
    conn.execute(
        insert(customers)
        .values(customer_id="CUS-1", name="Aurora Demo")
        .on_conflict_do_nothing()
    )
    conn.execute(
        insert(invoices)
        .values(
            [
                {
                    "invoice_id": invoice_id,
                    "customer_id": "CUS-1",
                    "total_minor": total,
                    "currency": "BRL",
                }
                for invoice_id, total in DEMO_INVOICES.items()
            ]
        )
        .on_conflict_do_nothing()
    )


class PaymentConflict(ValueError):
    """A payment ID is already recorded with different details."""


class PaymentRejected(ValueError):
    """The ledger cannot accept this payment (unknown invoice, overpayment)."""


@dataclass(frozen=True)
class ImportResult:
    status: Literal["inserted", "duplicate"]
    balance_minor: int


def record_payment(conn: sa.Connection, payment: Payment) -> ImportResult:
    """Apply a payment within the caller's transaction."""
    # Serialize writers for this invoice before reading the sum (READ COMMITTED).
    total = conn.execute(
        sa.select(invoices.c.total_minor)
        .where(invoices.c.invoice_id == payment.invoice_id)
        .with_for_update()
    ).scalar_one_or_none()
    if total is None:
        raise PaymentRejected("Unknown invoice: sync invoice data first")
    paid = conn.scalar(
        sa.select(sa.func.sum(payments.c.amount_minor)).where(
            payments.c.invoice_id == payment.invoice_id
        )
    )
    balance = int(total) - int(paid or 0)
    # A full replay is valid even after the balance reaches zero.
    if payment.amount_minor > balance:
        existing = conn.scalar(
            sa.select(payments.c.payment_id).where(
                payments.c.payment_id == payment.payment_id
            )
        )
        if existing is None:
            raise PaymentRejected("Payment exceeds outstanding balance")
    added = conn.scalar(
        insert(payments)
        .values(**payment.model_dump())
        .on_conflict_do_nothing()
        .returning(payments.c.payment_id)
    )
    if added is None:
        stored = conn.execute(
            sa.select(
                payments.c.invoice_id, payments.c.amount_minor, payments.c.currency
            ).where(payments.c.payment_id == payment.payment_id)
        ).one()
        if tuple(stored) != (
            payment.invoice_id,
            payment.amount_minor,
            payment.currency,
        ):
            raise PaymentConflict("Payment ID conflict: original data preserved")
        return ImportResult("duplicate", balance)
    return ImportResult("inserted", balance - payment.amount_minor)
