"""Inbox worker: claims, ERP verification and atomic ledger application."""

import json
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
import sqlalchemy as sa

import ledger
import webhooks
import worker
from erp_client import ERPError, Payment, PaymentNotFound

pytestmark = pytest.mark.skipif(
    os.getenv("FINOPS_TEST_DB") != "1",
    reason="Set FINOPS_TEST_DB=1 for PostgreSQL tests",
)
FULL = Payment(
    payment_id="PAY-731", invoice_id="INV-1042", amount_minor=12500, currency="BRL"
)


def event(event_id: str, payment: Payment = FULL) -> webhooks.PaymentReceived:
    return webhooks.PaymentReceived(
        event_type="payment.received.v1", event_id=event_id, **payment.model_dump()
    )


def receive(db: sa.Engine, *events: webhooks.PaymentReceived) -> None:
    store = webhooks.inbox_store(db)
    for item in events:
        assert store(item) == "accepted"


def erp(*records: Payment) -> Callable[[str], Payment]:
    by_id = {record.payment_id: record for record in records}

    def fetch(payment_id: str) -> Payment:
        if payment_id not in by_id:
            raise PaymentNotFound("Payment not found")
        return by_id[payment_id]

    return fetch


def seeded(db: sa.Engine) -> sa.Engine:
    with db.begin() as conn:
        ledger.seed_demo(conn)
    return db


def payments(db: sa.Engine) -> list[tuple[str, int]]:
    with db.connect() as conn:
        rows = conn.execute(
            sa.select(
                ledger.payments.c.payment_id, ledger.payments.c.amount_minor
            ).order_by(ledger.payments.c.payment_id)
        )
        return [(row.payment_id, row.amount_minor) for row in rows]


def statuses(db: sa.Engine) -> dict[str, tuple[str, str | None]]:
    events = ledger.inbox_events
    with db.connect() as conn:
        rows = conn.execute(
            sa.select(events.c.event_id, events.c.status, events.c.outcome)
        )
        return {row.event_id: (row.status, row.outcome) for row in rows}


def expire_claims(db: sa.Engine) -> None:
    with db.begin() as conn:
        conn.execute(
            sa.update(ledger.inbox_events).values(
                claimed_until=sa.func.now() - sa.text("interval '1 second'")
            )
        )


def test_two_notifications_produce_one_payment(db: sa.Engine) -> None:
    receive(seeded(db), event("EVT-901"), event("EVT-902"))
    results = worker.drain(db, erp(FULL))
    assert [(r.event_id, r.outcome) for r in results] == [
        ("EVT-901", "inserted"),
        ("EVT-902", "duplicate"),
    ]
    assert payments(db) == [("PAY-731", 12500)]
    assert statuses(db) == {
        "EVT-901": ("processed", "inserted"),
        "EVT-902": ("processed", "duplicate"),
    }


def test_partial_payments_count_even_when_delivered_out_of_order(db: sa.Engine) -> None:
    first = FULL.model_copy(update={"amount_minor": 5000})
    second = FULL.model_copy(update={"payment_id": "PAY-732", "amount_minor": 7500})
    receive(seeded(db), event("EVT-911", second), event("EVT-910", first))
    results = worker.drain(db, erp(first, second))
    assert [r.outcome for r in results] == ["inserted", "inserted"]
    assert payments(db) == [("PAY-731", 5000), ("PAY-732", 7500)]


def test_competing_workers_apply_each_event_once(db: sa.Engine) -> None:
    receive(seeded(db), *(event(f"EVT-9{n:02}") for n in range(8)))
    start = Barrier(4, timeout=10)

    def run() -> list[worker.Result]:
        start.wait()
        return worker.drain(db, erp(FULL))

    with ThreadPoolExecutor(max_workers=4) as pool:
        handled = [
            r.event_id for batch in pool.map(lambda _: run(), range(4)) for r in batch
        ]
    assert sorted(handled) == [f"EVT-9{n:02}" for n in range(8)]
    assert payments(db) == [("PAY-731", 12500)]
    outcomes = [outcome or "" for _, outcome in statuses(db).values()]
    assert sorted(outcomes) == ["duplicate"] * 7 + ["inserted"]


def test_abandoned_claim_is_recovered_without_double_apply(db: sa.Engine) -> None:
    receive(seeded(db), event("EVT-901"))
    stalled = worker.claim_next(db, lease_seconds=60)
    assert stalled is not None
    assert worker.claim_next(db, lease_seconds=60) is None
    expire_claims(db)
    assert [r.outcome for r in worker.drain(db, erp(FULL))] == ["inserted"]
    late = worker.complete(db, stalled, payment=FULL)
    assert late.status == "lost_claim"
    assert payments(db) == [("PAY-731", 12500)]


def test_crash_between_payment_and_completion_commits_neither(
    db: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    receive(seeded(db), event("EVT-901"))

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("worker stopped")

    monkeypatch.setattr(worker, "_finish", crash)
    with pytest.raises(RuntimeError, match="worker stopped"):
        worker.process_next(db, erp(FULL))
    assert payments(db) == []
    assert statuses(db) == {"EVT-901": ("pending", None)}
    monkeypatch.undo()
    expire_claims(db)
    assert [r.outcome for r in worker.drain(db, erp(FULL))] == ["inserted"]
    assert payments(db) == [("PAY-731", 12500)]


@pytest.mark.parametrize(
    ("record", "detail"),
    [
        (FULL.model_copy(update={"amount_minor": 12000}), "amount_minor"),
        (FULL.model_copy(update={"invoice_id": "INV-1043"}), "invoice_id"),
    ],
)
def test_event_that_disagrees_with_erp_needs_review(
    db: sa.Engine, record: Payment, detail: str
) -> None:
    receive(seeded(db), event("EVT-901"))
    [result] = worker.drain(db, erp(record))
    assert result.status == "needs_review"
    assert detail in (result.detail or "")
    assert payments(db) == []


def test_payment_missing_from_erp_needs_review(db: sa.Engine) -> None:
    receive(seeded(db), event("EVT-901"))
    [result] = worker.drain(db, erp())
    assert (result.status, result.detail) == (
        "needs_review",
        "ERP has no record of PAY-731",
    )
    assert payments(db) == []


def test_ledger_rejection_preserves_the_original_payment(db: sa.Engine) -> None:
    original = FULL.model_copy(update={"amount_minor": 5000})
    with seeded(db).begin() as conn:
        ledger.record_payment(conn, original)
    receive(db, event("EVT-901"))
    [result] = worker.drain(db, erp(FULL))
    assert result.status == "needs_review"
    assert "conflict" in (result.detail or "")
    assert payments(db) == [("PAY-731", 5000)]


def test_unknown_invoice_needs_review(db: sa.Engine) -> None:
    receive(db, event("EVT-901"))
    [result] = worker.drain(db, erp(FULL))
    assert result.status == "needs_review"
    assert "Unknown invoice" in (result.detail or "")


def test_unavailable_erp_defers_without_spinning(db: sa.Engine) -> None:
    receive(seeded(db), event("EVT-901"))

    def down(payment_id: str) -> Payment:
        raise ERPError("ERP unavailable")

    assert [(r.status, r.detail) for r in worker.drain(db, down)] == [
        ("deferred", "ERP unavailable")
    ]
    assert worker.drain(db, down) == []
    assert statuses(db) == {"EVT-901": ("pending", None)}


def test_cli_prints_one_line_per_event(
    db: sa.Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    receive(seeded(db), event("EVT-901"), event("EVT-902"))
    monkeypatch.setattr(ledger, "database", lambda: db)
    monkeypatch.setattr(worker, "fetch_payment", lambda api, payment_id: FULL)
    assert worker.main([]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["outcome"] for line in lines] == ["inserted", "duplicate"]
