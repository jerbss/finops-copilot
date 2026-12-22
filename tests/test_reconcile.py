"""Reconciliation against the ERP, including interruptions and concurrent webhooks."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
import sqlalchemy as sa

import ledger
import reconcile
import webhooks
import worker
from erp_client import ERPError, Payment, PaymentPage

pytestmark = pytest.mark.skipif(
    os.getenv("FINOPS_TEST_DB") != "1",
    reason="Set FINOPS_TEST_DB=1 for PostgreSQL tests",
)


def pay(payment_id: str, invoice_id: str, amount: int) -> Payment:
    return Payment(
        payment_id=payment_id,
        invoice_id=invoice_id,
        amount_minor=amount,
        currency="BRL",
    )


FULL = pay("PAY-731", "INV-1042", 12500)
PARTIAL_A = pay("PAY-740", "INV-1043", 10000)
PARTIAL_B = pay("PAY-741", "INV-1043", 20000)


def erp_pages(*pages: list[Payment], fail_on: int | None = None) -> reconcile.ListPage:
    by_cursor: dict[str | None, PaymentPage] = {}
    cursor: str | None = None
    for number, items in enumerate(pages):
        last = number == len(pages) - 1
        nxt = None if last else items[-1].payment_id
        by_cursor[cursor] = PaymentPage(items=items, next_cursor=nxt)
        cursor = nxt
    calls = 0

    def list_page(after: str | None) -> PaymentPage:
        nonlocal calls
        calls += 1
        if fail_on is not None and calls == fail_on:
            raise ERPError("ERP request timed out")
        return by_cursor[after]

    return list_page


def seeded(db: sa.Engine) -> sa.Engine:
    with db.begin() as conn:
        ledger.seed_demo(conn)
    return db


def payments(db: sa.Engine) -> dict[str, int]:
    with db.connect() as conn:
        rows = conn.execute(
            sa.select(ledger.payments.c.payment_id, ledger.payments.c.amount_minor)
        )
        return {row.payment_id: row.amount_minor for row in rows}


def test_payment_without_a_webhook_is_recovered_once(db: sa.Engine) -> None:
    list_page = erp_pages([FULL, PARTIAL_A], [PARTIAL_B])
    first = reconcile.run(seeded(db), list_page)
    assert (first.status, first.scanned, first.inserted, first.duplicate) == (
        "completed",
        3,
        3,
        0,
    )
    second = reconcile.run(db, list_page)
    assert (second.inserted, second.duplicate) == (0, 3)
    assert payments(db) == {"PAY-731": 12500, "PAY-740": 10000, "PAY-741": 20000}


def test_late_webhook_after_reconciliation_is_a_duplicate(db: sa.Engine) -> None:
    reconcile.run(seeded(db), erp_pages([FULL]))
    webhooks.inbox_store(db)(
        webhooks.PaymentReceived(
            event_type="payment.received.v1", event_id="EVT-901", **FULL.model_dump()
        )
    )
    [result] = worker.drain(db, lambda _: FULL)
    assert (result.status, result.outcome) == ("processed", "duplicate")
    assert payments(db) == {"PAY-731": 12500}


def test_conflicts_and_rejections_are_reported_not_overwritten(db: sa.Engine) -> None:
    with seeded(db).begin() as conn:
        ledger.record_payment(conn, FULL.model_copy(update={"amount_minor": 5000}))
        ledger.record_payment(conn, pay("PAY-999", "INV-1044", 1000))
    orphan = pay("PAY-760", "INV-1099", 4000)
    summary = reconcile.run(db, erp_pages([FULL, orphan]))
    assert (summary.conflict, summary.rejected, summary.unknown_to_erp) == (
        1,
        1,
        ["PAY-999"],
    )
    findings = {f.payment_id: (f.result, f.detail) for f in summary.findings}
    assert findings["PAY-731"][0] == "conflict"
    assert findings["PAY-760"] == (
        "rejected",
        "Unknown invoice: sync invoice data first",
    )
    assert payments(db) == {"PAY-731": 5000, "PAY-999": 1000}


def test_interrupted_scan_keeps_progress_and_a_rerun_completes(db: sa.Engine) -> None:
    pages = ([FULL], [PARTIAL_A, PARTIAL_B])
    failed = reconcile.run(seeded(db), erp_pages(*pages, fail_on=2))
    assert (failed.status, failed.inserted, failed.error) == (
        "failed",
        1,
        "ERP request timed out",
    )
    assert failed.unknown_to_erp == []
    done = reconcile.run(db, erp_pages(*pages))
    assert (done.status, done.inserted, done.duplicate) == ("completed", 2, 1)
    with db.connect() as conn:
        runs = conn.execute(
            sa.select(
                ledger.reconciliation_runs.c.status,
                ledger.reconciliation_runs.c.inserted,
            ).order_by(ledger.reconciliation_runs.c.run_id)
        ).all()
    assert [tuple(r) for r in runs] == [("failed", 1), ("completed", 2)]


def test_reconciliation_and_webhook_processing_race_safely(db: sa.Engine) -> None:
    seeded(db)
    store = webhooks.inbox_store(db)
    for event_id in ("EVT-901", "EVT-902"):
        store(
            webhooks.PaymentReceived(
                event_type="payment.received.v1", event_id=event_id, **FULL.model_dump()
            )
        )
    start = Barrier(2, timeout=10)
    list_page = erp_pages([FULL])

    def via_reconcile() -> list[str]:
        start.wait()
        summary = reconcile.run(db, list_page)
        return ["inserted"] * summary.inserted + ["duplicate"] * summary.duplicate

    def via_worker() -> list[str]:
        start.wait()
        return [r.outcome or r.status for r in worker.drain(db, lambda _: FULL)]

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [
            x
            for f in (pool.submit(via_reconcile), pool.submit(via_worker))
            for x in f.result()
        ]
    assert sorted(outcomes) == ["duplicate", "duplicate", "inserted"]
    assert payments(db) == {"PAY-731": 12500}


def test_cli_reports_findings_and_summary(
    db: sa.Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(db)
    monkeypatch.setattr(ledger, "database", lambda: db)
    pages = {
        None: PaymentPage(
            items=[FULL, pay("PAY-760", "INV-1099", 4000)], next_cursor=None
        )
    }
    monkeypatch.setattr(
        reconcile, "list_payments", lambda api, after, limit: pages[after]
    )
    assert reconcile.main([]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines[0] == {"payment_id": "PAY-731", "result": "inserted", "detail": None}
    assert lines[1]["result"] == "rejected"
    assert lines[-1]["status"] == "completed" and lines[-1]["scanned"] == 2


def test_demo_runs_end_to_end() -> None:
    import demo

    report = demo.run(quiet=True)
    assert report["balances"] == {"INV-1042": 0, "INV-1043": 0, "INV-1044": 0}
    assert report["payments"] == 4
    assert report["deliveries"] == [202, 200, 202]
    assert report["outage_attempts"] == 3
    assert report["reconciliation"]["inserted"] == 2
