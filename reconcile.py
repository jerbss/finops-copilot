"""Compare ERP payments with the ledger and record anything a webhook missed.

Usage: python -m reconcile [--erp-port 8765] [--page-size 50]

Safe to run repeatedly, for example from cron: each payment is applied through
the idempotent ledger. Conflicts and rejections are reported, never overwritten.
"""

import argparse
import json
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Literal

import httpx2 as http
import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

import ledger
from erp_client import ERPError, Payment, PaymentPage, list_payments

ListPage = Callable[[str | None], PaymentPage]
Outcome = Literal["inserted", "duplicate", "conflict", "rejected"]
runs = ledger.reconciliation_runs


@dataclass(frozen=True)
class Finding:
    payment_id: str
    result: Outcome
    detail: str | None = None


@dataclass
class Summary:
    run_id: int
    status: Literal["completed", "failed"]
    scanned: int = 0
    inserted: int = 0
    duplicate: int = 0
    conflict: int = 0
    rejected: int = 0
    unknown_to_erp: list[str] = field(default_factory=list)
    error: str | None = None
    findings: list[Finding] = field(default_factory=list)


def apply(engine: sa.Engine, payment: Payment) -> Finding:
    """Record one ERP payment in its own short transaction."""
    try:
        with engine.begin() as conn:
            status = ledger.record_payment(conn, payment).status
    except ledger.PaymentConflict as exc:
        return Finding(payment.payment_id, "conflict", str(exc))
    except ledger.PaymentRejected as exc:
        return Finding(payment.payment_id, "rejected", str(exc))
    return Finding(payment.payment_id, status)


def _local_payment_ids(engine: sa.Engine) -> set[str]:
    with engine.connect() as conn:
        return set(conn.scalars(sa.select(ledger.payments.c.payment_id)))


def run(engine: sa.Engine, list_page: ListPage) -> Summary:
    """Scan every ERP page. A failure keeps progress; the next run resumes safely."""
    with engine.begin() as conn:
        run_id = int(
            conn.execute(sa.insert(runs).returning(runs.c.run_id)).scalar_one()
        )
    counts: Counter[str] = Counter()
    findings: list[Finding] = []
    seen: set[str] = set()
    cursor: str | None = None
    error: str | None = None
    try:
        while True:
            page = list_page(cursor)
            for payment in page.items:
                seen.add(payment.payment_id)
                finding = apply(engine, payment)
                counts[finding.result] += 1
                if finding.result != "duplicate":
                    findings.append(finding)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
    except ERPError as exc:
        error = str(exc)
    except BaseException as exc:
        _close(engine, run_id, "failed", counts, None, type(exc).__name__)
        raise
    # Only a complete scan can show that a local payment is unknown to the ERP.
    unknown = None if error else sorted(_local_payment_ids(engine) - seen)
    status: Literal["completed", "failed"] = "failed" if error else "completed"
    _close(engine, run_id, status, counts, unknown, error)
    return Summary(
        run_id=run_id,
        status=status,
        scanned=len(seen),
        inserted=counts["inserted"],
        duplicate=counts["duplicate"],
        conflict=counts["conflict"],
        rejected=counts["rejected"],
        unknown_to_erp=unknown or [],
        error=error,
        findings=findings,
    )


def _close(
    engine: sa.Engine,
    run_id: int,
    status: str,
    counts: Counter[str],
    unknown: list[str] | None,
    error: str | None,
) -> None:
    with engine.begin() as conn:
        conn.execute(
            sa.update(runs)
            .where(runs.c.run_id == run_id)
            .values(
                status=status,
                finished_at=sa.func.now(),
                scanned=sum(counts.values()),
                inserted=counts["inserted"],
                duplicate=counts["duplicate"],
                conflict=counts["conflict"],
                rejected=counts["rejected"],
                unknown_to_erp=None if unknown is None else len(unknown),
                error=error,
            )
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--erp-port", type=int, default=8765)
    parser.add_argument("--page-size", type=int, default=50)
    args = parser.parse_args(argv)
    if not 1 <= args.erp_port <= 65535 or not 1 <= args.page_size <= 100:
        parser.error("Port must be 1-65535 and page size 1-100")
    try:
        engine = ledger.database()
        with http.Client(
            base_url=f"http://127.0.0.1:{args.erp_port}", trust_env=False
        ) as api:

            def list_page(after: str | None) -> PaymentPage:
                return list_payments(api, after, args.page_size)

            summary = run(engine, list_page)
    except SQLAlchemyError:
        print(
            "Database operation failed. Check PostgreSQL and migrations.",
            file=sys.stderr,
        )
        return 1
    for finding in summary.findings:
        print(json.dumps(asdict(finding)))
    report = {k: v for k, v in asdict(summary).items() if k != "findings"}
    print(json.dumps(report))
    return 0 if summary.status == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
