"""Seed fictional invoices for an investigation: partial, disputed and overdue.

Usage: python -m demo_cases

Payments are not seeded. They exist in the ERP simulator and reach the ledger
through webhooks or `python -m reconcile`, like any other payment.
"""

import sys
from datetime import UTC, date, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

import ledger
from invoice_case import local_date

CUSTOMERS = {"CUS-2": "Boreal Demo", "CUS-3": "Cobalto Demo"}
# invoice: (customer, total in centavos, days since the due date)
INVOICES = {
    "INV-1051": ("CUS-2", 20000, 18),  # the ERP has a partial payment
    "INV-1052": ("CUS-3", 18000, 12),  # disputed; the ERP has the full payment
    "INV-1053": ("CUS-2", 9000, 40),  # no payment anywhere
}
# Due dates for the v0.1.0 invoices, recorded before this column existed.
EARLIER_INVOICES = {"INV-1042": 35, "INV-1043": 20, "INV-1044": 5}


def seed(conn: sa.Connection, now: datetime) -> None:
    """Safe to repeat: existing records and dates are kept."""
    today = local_date(now)

    def ago(days: int) -> date:
        return today - timedelta(days=days)

    ledger.seed_demo(conn)
    for invoice_id, days in EARLIER_INVOICES.items():
        conn.execute(
            sa.update(ledger.invoices)
            .where(
                ledger.invoices.c.invoice_id == invoice_id,
                ledger.invoices.c.due_date.is_(None),
            )
            .values(due_date=ago(days))
        )
    rows: list[tuple[sa.Table, list[dict[str, object]]]] = [
        (
            ledger.customers,
            [{"customer_id": key, "name": name} for key, name in CUSTOMERS.items()],
        ),
        (
            ledger.invoices,
            [
                {
                    "invoice_id": invoice_id,
                    "customer_id": customer_id,
                    "total_minor": total,
                    "currency": "BRL",
                    "due_date": ago(days),
                }
                for invoice_id, (customer_id, total, days) in INVOICES.items()
            ],
        ),
        (
            ledger.customer_contacts,
            [
                {
                    "contact_id": contact_id,
                    "invoice_id": invoice_id,
                    "kind": kind,
                    "channel": "email",
                    "sent_on": ago(days),
                }
                for contact_id, invoice_id, kind, days in (
                    ("CON-1", "INV-1051", "reminder", 7),
                    ("CON-2", "INV-1052", "reminder", 2),
                    ("CON-3", "INV-1053", "reminder", 29),
                    ("CON-4", "INV-1053", "reminder", 18),
                )
            ],
        ),
        (
            ledger.invoice_disputes,
            [
                {
                    "dispute_id": "DIS-1",
                    "invoice_id": "INV-1052",
                    "reason": "Customer says the invoice was already paid.",
                    "opened_on": ago(1),
                }
            ],
        ),
    ]
    for table, values in rows:
        conn.execute(insert(table).values(values).on_conflict_do_nothing())


def main() -> int:
    try:
        with ledger.database().begin() as conn:
            seed(conn, datetime.now(UTC))
    except SQLAlchemyError:
        print(
            "Database operation failed. Check PostgreSQL and migrations.",
            file=sys.stderr,
        )
        return 1
    print(f"Demo cases are present: {', '.join([*EARLIER_INVOICES, *INVOICES])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
