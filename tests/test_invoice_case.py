"""Invoice read model: what is known, what is confirmed and what is missing."""

import json
import os
from datetime import UTC, date, datetime, timedelta

import pytest
import sqlalchemy as sa

import demo_cases
import erp
import invoice_case
import ledger
import reconcile
import webhooks
from erp_client import Payment, PaymentPage

pytestmark = pytest.mark.skipif(
    os.getenv("FINOPS_TEST_DB") != "1",
    reason="Set FINOPS_TEST_DB=1 for PostgreSQL tests",
)
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
PARTIAL, DISPUTED, OVERDUE = "INV-1051", "INV-1052", "INV-1053"


@pytest.fixture
def cases(db: sa.Engine) -> sa.Engine:
    with db.begin() as conn:
        demo_cases.seed(conn, NOW)
    return db


def synced(db: sa.Engine, finished: datetime, status: str = "completed") -> None:
    with db.begin() as conn:
        conn.execute(
            sa.insert(ledger.reconciliation_runs).values(
                started_at=finished, finished_at=finished, status=status
            )
        )


def pay(db: sa.Engine, payment_id: str) -> None:
    payment = Payment.model_validate(erp.PAYMENTS[payment_id].model_dump())
    with db.begin() as conn:
        ledger.record_payment(conn, payment)


def view(db: sa.Engine, invoice_id: str) -> invoice_case.InvoiceCase:
    return invoice_case.get_case(db, invoice_id, NOW)


def test_paid_invoice_owes_nothing_even_when_sync_is_stale(cases: sa.Engine) -> None:
    pay(cases, "PAY-731")
    case = view(cases, "INV-1042")
    assert (case.status, case.confirmed_outstanding_minor) == ("paid", 0)
    assert case.days_overdue == 0
    assert [p.payment_id for p in case.payments] == ["PAY-731"]


def test_partial_payment_leaves_the_confirmed_remainder(cases: sa.Engine) -> None:
    pay(cases, "PAY-770")
    synced(cases, NOW - timedelta(hours=1))
    case = view(cases, PARTIAL)
    assert case.status == "overdue"
    assert (case.paid_minor, case.confirmed_outstanding_minor) == (6000, 14000)
    assert case.reasons == ()


@pytest.mark.parametrize(
    ("age", "state"),
    [(timedelta(hours=24), "overdue"), (timedelta(hours=25), "unconfirmed")],
)
def test_debt_is_confirmed_only_within_24_hours_of_a_sync(
    cases: sa.Engine, age: timedelta, state: str
) -> None:
    synced(cases, NOW - age)
    assert view(cases, OVERDUE).status == state


def test_stale_sync_shows_the_recorded_balance_but_confirms_none(
    cases: sa.Engine,
) -> None:
    synced(cases, NOW - timedelta(days=3))
    case = view(cases, OVERDUE)
    assert case.recorded_outstanding_minor == 9000
    assert case.confirmed_outstanding_minor is None
    assert case.reasons == ("sync_stale",)
    assert case.sync.state == "stale"


def test_never_synced_is_not_the_same_as_stale(cases: sa.Engine) -> None:
    case = view(cases, OVERDUE)
    assert (case.sync.state, case.sync.last_success) == ("never", None)
    assert case.reasons == ("never_synced",)


def test_failed_run_does_not_refresh_the_sync_time(cases: sa.Engine) -> None:
    synced(cases, NOW - timedelta(days=3))
    synced(cases, NOW - timedelta(hours=1), status="failed")
    sync = view(cases, OVERDUE).sync
    assert sync.last_success == NOW - timedelta(days=3)
    assert sync.state == "stale"
    assert sync.last_run_failed


def test_unapplied_notification_blocks_confirmation(cases: sa.Engine) -> None:
    synced(cases, NOW - timedelta(hours=1))
    webhooks.inbox_store(cases)(
        webhooks.PaymentReceived(
            event_type="payment.received.v1",
            event_id="EVT-980",
            **erp.PAYMENTS["PAY-780"].model_dump(),
        )
    )
    case = view(cases, DISPUTED)
    assert case.status == "unconfirmed"
    assert case.reasons == ("unapplied_notification",)
    [event] = case.unapplied_notifications
    assert (event.event_id, event.payment_id, event.status) == (
        "EVT-980",
        "PAY-780",
        "pending",
    )
    assert view(cases, OVERDUE).status == "overdue"


def test_reconciling_the_disputed_invoice_settles_it(cases: sa.Engine) -> None:
    items = [Payment.model_validate(p.model_dump()) for p in erp.PAYMENTS.values()]
    before = view(cases, DISPUTED)
    assert before.status == "unconfirmed"
    assert before.dispute is not None
    reconcile.run(cases, lambda _: PaymentPage(items=items, next_cursor=None))
    after = invoice_case.get_case(cases, DISPUTED, datetime.now(UTC))
    assert after.status == "paid"
    assert [p.payment_id for p in after.payments] == ["PAY-780"]


def test_invoice_before_its_due_date_is_open(cases: sa.Engine) -> None:
    synced(cases, NOW - timedelta(hours=1))
    with cases.begin() as conn:
        conn.execute(
            sa.update(ledger.invoices)
            .where(ledger.invoices.c.invoice_id == OVERDUE)
            .values(due_date=date(2026, 12, 1))
        )
    case = view(cases, OVERDUE)
    assert (case.status, case.days_overdue) == ("open", 0)


def test_overdue_days_follow_the_local_calendar(cases: sa.Engine) -> None:
    """01:00 UTC on 2 December is still 1 December in Brazil."""
    synced(cases, NOW)
    with cases.begin() as conn:
        conn.execute(sa.update(ledger.invoices).values(due_date=date(2026, 12, 1)))
    late = datetime(2026, 12, 2, 1, 0, tzinfo=UTC)
    assert invoice_case.get_case(cases, OVERDUE, late).days_overdue == 0


def test_unknown_due_date_is_reported_as_unknown(cases: sa.Engine) -> None:
    synced(cases, NOW)
    with cases.begin() as conn:
        conn.execute(sa.update(ledger.invoices).values(due_date=None))
    case = view(cases, OVERDUE)
    assert (case.status, case.days_overdue) == ("unconfirmed", None)
    assert case.reasons == ("due_date_unknown",)


def test_contact_history_and_open_dispute_are_listed(cases: sa.Engine) -> None:
    case = view(cases, DISPUTED)
    assert [c.kind for c in case.contacts] == ["reminder"]
    assert case.dispute is not None
    assert "already paid" in case.dispute.reason
    assert view(cases, OVERDUE).dispute is None


def test_unknown_invoice_is_an_error(cases: sa.Engine) -> None:
    with pytest.raises(invoice_case.InvoiceNotFound, match="INV-9999"):
        view(cases, "INV-9999")


def test_seeding_twice_changes_nothing(cases: sa.Engine) -> None:
    def snapshot() -> list[object]:
        tables = (
            ledger.customers,
            ledger.invoices,
            ledger.customer_contacts,
            ledger.invoice_disputes,
            ledger.payments,
        )
        with cases.connect() as conn:
            return [sorted(map(str, conn.execute(sa.select(t)).all())) for t in tables]

    before = snapshot()
    with cases.begin() as conn:
        demo_cases.seed(conn, NOW + timedelta(days=9))
    assert snapshot() == before


def test_seeding_fills_due_dates_missing_from_older_databases(db: sa.Engine) -> None:
    with db.begin() as conn:
        ledger.seed_demo(conn)
        conn.execute(sa.update(ledger.invoices).values(due_date=None))
        demo_cases.seed(conn, NOW)
        dates = conn.scalars(sa.select(ledger.invoices.c.due_date)).all()
    assert len(dates) == 6
    assert None not in dates


def test_cli_prints_unknown_as_null(
    cases: sa.Engine,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(ledger, "database", lambda: cases)
    assert invoice_case.main([OVERDUE]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["confirmed_outstanding_minor"] is None
    assert shown["status"] == "unconfirmed"
    assert invoice_case.main(["INV-9999"]) == 3
