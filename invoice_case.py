"""Everything FinOps knows about one invoice, and how far it can be trusted.

Usage: python -m invoice_case INV-1052

A missing payment is not proof of a debt. The outstanding balance is confirmed
only when the ledger matched the ERP in the last 24 hours and no notification
for this invoice is waiting. See docs/adr/0008-invoice-status.md.
"""

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

import ledger

FRESH_FOR = timedelta(hours=24)  # Matches section COL-1 of the collections policy.
BUSINESS_ZONE = timezone(timedelta(hours=-3))  # Brazil has no daylight saving time.
INVOICE_ID = re.compile(r"INV-[0-9]+")

Status = Literal["paid", "open", "overdue", "unconfirmed"]
Reason = Literal[
    "never_synced", "sync_stale", "unapplied_notification", "due_date_unknown"
]


class InvoiceNotFound(LookupError):
    """FinOps has no invoice with this ID."""


@dataclass(frozen=True)
class SyncState:
    state: Literal["fresh", "stale", "never"]
    last_success: datetime | None
    last_run_failed: bool


@dataclass(frozen=True)
class PaymentView:
    payment_id: str
    amount_minor: int
    imported_at: datetime


@dataclass(frozen=True)
class Notification:
    event_id: str
    payment_id: str
    status: str
    detail: str | None
    received_at: datetime


@dataclass(frozen=True)
class Contact:
    contact_id: str
    kind: str
    channel: str
    sent_on: date


@dataclass(frozen=True)
class Dispute:
    dispute_id: str
    reason: str
    opened_on: date


@dataclass(frozen=True)
class InvoiceFacts:
    invoice_id: str
    customer_id: str
    customer_name: str
    currency: str
    total_minor: int
    paid_minor: int
    recorded_outstanding_minor: int
    confirmed_outstanding_minor: int | None
    due_date: date | None
    days_overdue: int | None
    status: Status
    reasons: tuple[Reason, ...]
    sync: SyncState
    payments: tuple[PaymentView, ...]
    unapplied_notifications: tuple[Notification, ...]
    dispute: Dispute | None


@dataclass(frozen=True)
class InvoiceCase(InvoiceFacts):
    """The facts plus the contact history, which not every role may read."""

    contacts: tuple[Contact, ...]


def local_date(now: datetime) -> date:
    return now.astimezone(BUSINESS_ZONE).date()


def sync_state(conn: sa.Connection, now: datetime) -> SyncState:
    runs = ledger.reconciliation_runs.c
    last_success = conn.scalar(
        sa.select(sa.func.max(runs.finished_at)).where(runs.status == "completed")
    )
    last_status = conn.scalar(
        sa.select(runs.status)
        .where(runs.status != "running")
        .order_by(runs.finished_at.desc(), runs.run_id.desc())
        .limit(1)
    )
    state: Literal["fresh", "stale", "never"] = "never"
    if last_success is not None:
        state = "fresh" if now - last_success <= FRESH_FOR else "stale"
    return SyncState(state, last_success, last_status == "failed")


def get_case(engine: sa.Engine, invoice_id: str, now: datetime) -> InvoiceCase:
    """Read one consistent snapshot. Never writes."""
    invoices, customers = ledger.invoices.c, ledger.customers.c
    payments, inbox = ledger.payments.c, ledger.inbox_events.c
    contacts, disputes = ledger.customer_contacts.c, ledger.invoice_disputes.c
    with engine.connect().execution_options(
        isolation_level="REPEATABLE READ", postgresql_readonly=True
    ) as conn:
        invoice = conn.execute(
            sa.select(ledger.invoices, customers.name)
            .join(ledger.customers)
            .where(invoices.invoice_id == invoice_id)
        ).one_or_none()
        if invoice is None:
            raise InvoiceNotFound(f"No invoice {invoice_id}")
        paid = [
            PaymentView(*row)
            for row in conn.execute(
                sa.select(
                    payments.payment_id, payments.amount_minor, payments.imported_at
                )
                .where(payments.invoice_id == invoice_id)
                .order_by(payments.imported_at, payments.payment_id)
            )
        ]
        waiting = [
            Notification(*row)
            for row in conn.execute(
                sa.select(
                    inbox.event_id,
                    inbox.payment_id,
                    inbox.status,
                    sa.func.coalesce(inbox.detail, inbox.last_error),
                    inbox.received_at,
                )
                .where(
                    inbox.payload["invoice_id"].astext == invoice_id,
                    inbox.status != "processed",
                )
                .order_by(inbox.received_at, inbox.event_id)
            )
        ]
        history = [
            Contact(*row)
            for row in conn.execute(
                sa.select(
                    contacts.contact_id,
                    contacts.kind,
                    contacts.channel,
                    contacts.sent_on,
                )
                .where(contacts.invoice_id == invoice_id)
                .order_by(contacts.sent_on, contacts.contact_id)
            )
        ]
        dispute = conn.execute(
            sa.select(disputes.dispute_id, disputes.reason, disputes.opened_on).where(
                disputes.invoice_id == invoice_id, disputes.closed_on.is_(None)
            )
        ).one_or_none()
        sync = sync_state(conn, now)

    paid_minor = sum(payment.amount_minor for payment in paid)
    outstanding = invoice.total_minor - paid_minor
    days: int | None = None
    if outstanding == 0:
        days = 0
    elif invoice.due_date:
        days = max(0, (local_date(now) - invoice.due_date).days)
    reasons: list[Reason] = []
    if outstanding > 0:
        if sync.state != "fresh":
            reasons.append("never_synced" if sync.state == "never" else "sync_stale")
        if waiting:
            reasons.append("unapplied_notification")
        if days is None:
            reasons.append("due_date_unknown")
    status: Status
    if outstanding == 0:
        status = "paid"
    elif reasons:
        status = "unconfirmed"
    else:
        status = "overdue" if days else "open"
    return InvoiceCase(
        invoice_id=invoice.invoice_id,
        customer_id=invoice.customer_id,
        customer_name=invoice.name,
        currency=invoice.currency,
        total_minor=invoice.total_minor,
        paid_minor=paid_minor,
        recorded_outstanding_minor=outstanding,
        confirmed_outstanding_minor=None if status == "unconfirmed" else outstanding,
        due_date=invoice.due_date,
        days_overdue=days,
        status=status,
        reasons=tuple(reasons),
        sync=sync,
        payments=tuple(paid),
        unapplied_notifications=tuple(waiting),
        contacts=tuple(history),
        dispute=Dispute(*dispute) if dispute else None,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("invoice_id", help="Example: INV-1052")
    args = parser.parse_args(argv)
    if not INVOICE_ID.fullmatch(args.invoice_id):
        print("Invalid invoice ID: expected INV- followed by digits", file=sys.stderr)
        return 2
    try:
        now = datetime.now(BUSINESS_ZONE)
        case = get_case(ledger.database(), args.invoice_id, now)
    except InvoiceNotFound as exc:
        print(exc, file=sys.stderr)
        return 3
    except SQLAlchemyError:
        print(
            "Database operation failed. Check PostgreSQL and migrations.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(asdict(case), default=str, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
