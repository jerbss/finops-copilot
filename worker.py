"""Apply pending webhook events to the ledger, one claimed event at a time.

Each event is claimed with a short lease, verified against the ERP outside any
database transaction, then applied and marked complete in a single transaction.
See docs/adr/0004-inbox-worker.md.
"""

import argparse
import json
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Literal

import httpx2 as http
import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

import ledger
from erp_client import ERPError, Payment, PaymentNotFound, fetch_payment

LEASE_SECONDS = 30.0
COMPARED_FIELDS = ("invoice_id", "amount_minor", "currency")
events = ledger.inbox_events
Fetch = Callable[[str], Payment]


@dataclass(frozen=True)
class Claim:
    event_id: str
    token: uuid.UUID
    payment: Payment


@dataclass(frozen=True)
class Result:
    event_id: str
    status: Literal["processed", "needs_review", "deferred", "lost_claim"]
    outcome: Literal["inserted", "duplicate"] | None = None
    detail: str | None = None


def _lease(seconds: float) -> sa.ColumnElement[datetime]:
    return sa.func.now() + sa.func.make_interval(0, 0, 0, 0, 0, 0, seconds)


def claim_next(engine: sa.Engine, lease_seconds: float = LEASE_SECONDS) -> Claim | None:
    """Lease the oldest pending event no other worker holds. Commits the lease."""
    token = uuid.uuid4()
    available = sa.or_(
        events.c.claimed_until.is_(None), events.c.claimed_until < sa.func.now()
    )
    oldest = (
        sa.select(events.c.event_id)
        .where(events.c.status == "pending", available)
        .order_by(events.c.received_at, events.c.event_id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    with engine.begin() as conn:
        row = conn.execute(
            sa.update(events)
            .where(events.c.event_id == oldest)
            .values(claim_token=token, claimed_until=_lease(lease_seconds))
            .returning(events.c.event_id, events.c.payload)
        ).one_or_none()
    if row is None:
        return None
    payload = {key: row.payload[key] for key in Payment.model_fields}
    return Claim(row.event_id, token, Payment.model_validate(payload))


def _finish(
    conn: sa.Connection,
    claim: Claim,
    outcome: Literal["inserted", "duplicate"] | None,
    detail: str | None,
) -> None:
    conn.execute(
        sa.update(events)
        .where(events.c.event_id == claim.event_id)
        .values(
            status="processed" if outcome else "needs_review",
            outcome=outcome,
            detail=detail,
            processed_at=sa.func.now(),
            claim_token=None,
            claimed_until=None,
        )
    )


def complete(
    engine: sa.Engine,
    claim: Claim,
    *,
    payment: Payment | None = None,
    review: str | None = None,
) -> Result:
    """Apply the payment and close the event atomically, if the lease is still ours."""
    with engine.begin() as conn:
        owned = conn.scalar(
            sa.select(events.c.event_id)
            .where(
                events.c.event_id == claim.event_id,
                events.c.claim_token == claim.token,
                events.c.status == "pending",
            )
            .with_for_update()
        )
        if owned is None:
            return Result(claim.event_id, "lost_claim")
        outcome: Literal["inserted", "duplicate"] | None = None
        if payment is not None:
            try:
                with conn.begin_nested():
                    outcome = ledger.record_payment(conn, payment).status
            except ValueError as exc:
                review = str(exc)
        _finish(conn, claim, outcome, review)
    if outcome is None:
        return Result(claim.event_id, "needs_review", detail=review)
    return Result(claim.event_id, "processed", outcome=outcome)


def defer(engine: sa.Engine, claim: Claim, detail: str, delay: float) -> Result:
    """Keep the event pending but unclaimable until the delay passes."""
    with engine.begin() as conn:
        conn.execute(
            sa.update(events)
            .where(
                events.c.event_id == claim.event_id, events.c.claim_token == claim.token
            )
            .values(claim_token=None, claimed_until=_lease(delay))
        )
    return Result(claim.event_id, "deferred", detail=detail)


def process_next(
    engine: sa.Engine, fetch: Fetch, lease_seconds: float = LEASE_SECONDS
) -> Result | None:
    claim = claim_next(engine, lease_seconds)
    if claim is None:
        return None
    event = claim.payment
    try:
        record = fetch(event.payment_id)
    except PaymentNotFound:
        return complete(
            engine, claim, review=f"ERP has no record of {event.payment_id}"
        )
    except ERPError as exc:
        return defer(engine, claim, str(exc), lease_seconds)
    differs = [f for f in COMPARED_FIELDS if getattr(record, f) != getattr(event, f)]
    if differs:
        detail = "Event differs from ERP record: " + ", ".join(differs)
        return complete(engine, claim, review=detail)
    return complete(engine, claim, payment=record)


def drain(
    engine: sa.Engine, fetch: Fetch, lease_seconds: float = LEASE_SECONDS
) -> list[Result]:
    """Process events until none is available to this worker."""
    results = []
    while (result := process_next(engine, fetch, lease_seconds)) is not None:
        results.append(result)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--erp-port", type=int, default=8765)
    parser.add_argument("--lease", type=float, default=LEASE_SECONDS)
    parser.add_argument("--watch", action="store_true", help="Keep polling for events")
    parser.add_argument("--interval", type=float, default=2.0)
    args = parser.parse_args(argv)
    if not 1 <= args.erp_port <= 65535 or args.lease <= 0 or args.interval <= 0:
        parser.error("Port, lease and interval must be positive")
    try:
        engine = ledger.database()
        with http.Client(
            base_url=f"http://127.0.0.1:{args.erp_port}", trust_env=False
        ) as api:
            while True:
                for result in drain(
                    engine, lambda pid: fetch_payment(api, pid), args.lease
                ):
                    print(json.dumps(asdict(result)), flush=True)
                if not args.watch:
                    return 0
                time.sleep(args.interval)
    except SQLAlchemyError:
        print(
            "Database operation failed. Check PostgreSQL and migrations.",
            file=sys.stderr,
        )
    except KeyboardInterrupt:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
