"""Apply pending webhook events to the ledger, one claimed event at a time.

Each event is claimed with a short lease, verified against the ERP outside any
database transaction, then applied and marked complete in a single transaction.
Transient ERP failures are retried with bounded exponential backoff; exhausted
events are dead-lettered. See docs/adr/0004-inbox-worker.md and 0005.
"""

import argparse
import json
import random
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
class RetryPolicy:
    max_attempts: int = 5
    base_seconds: float = 2.0
    cap_seconds: float = 300.0

    def delay(self, attempt: int, rng: Callable[[], float] = random.random) -> float:
        """Exponential backoff with equal jitter: half to all of the capped step."""
        step = min(self.cap_seconds, self.base_seconds * 2 ** min(attempt - 1, 30))
        return step / 2 + step / 2 * rng()


DEFAULT_POLICY = RetryPolicy()


@dataclass(frozen=True)
class Claim:
    event_id: str
    token: uuid.UUID
    payment: Payment
    attempts: int


@dataclass(frozen=True)
class Result:
    event_id: str
    status: Literal["processed", "needs_review", "deferred", "dead", "lost_claim"]
    outcome: Literal["inserted", "duplicate"] | None = None
    detail: str | None = None
    attempts: int | None = None


def _lease(seconds: float) -> sa.ColumnElement[datetime]:
    return sa.func.now() + sa.func.make_interval(0, 0, 0, 0, 0, 0, seconds)


def claim_next(engine: sa.Engine, lease_seconds: float = LEASE_SECONDS) -> Claim | None:
    """Lease the oldest due event no other worker holds. Commits the lease.

    Every claim counts as an attempt, so a worker that crashes repeatedly on the
    same event eventually dead-letters it instead of looping forever.
    """
    token = uuid.uuid4()
    unleased = sa.or_(
        events.c.claimed_until.is_(None), events.c.claimed_until < sa.func.now()
    )
    due = sa.or_(
        events.c.next_attempt_at.is_(None), events.c.next_attempt_at <= sa.func.now()
    )
    oldest = (
        sa.select(events.c.event_id)
        .where(events.c.status == "pending", unleased, due)
        .order_by(events.c.received_at, events.c.event_id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    with engine.begin() as conn:
        row = conn.execute(
            sa.update(events)
            .where(events.c.event_id == oldest)
            .values(
                claim_token=token,
                claimed_until=_lease(lease_seconds),
                attempts=events.c.attempts + 1,
            )
            .returning(events.c.event_id, events.c.payload, events.c.attempts)
        ).one_or_none()
    if row is None:
        return None
    payload = {key: row.payload[key] for key in Payment.model_fields}
    return Claim(row.event_id, token, Payment.model_validate(payload), row.attempts)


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
            return Result(claim.event_id, "lost_claim", attempts=claim.attempts)
        outcome: Literal["inserted", "duplicate"] | None = None
        if payment is not None:
            try:
                with conn.begin_nested():
                    outcome = ledger.record_payment(conn, payment).status
            except ValueError as exc:
                review = str(exc)
        _finish(conn, claim, outcome, review)
    if outcome is None:
        return Result(
            claim.event_id, "needs_review", detail=review, attempts=claim.attempts
        )
    return Result(claim.event_id, "processed", outcome=outcome, attempts=claim.attempts)


def retry_later(
    engine: sa.Engine, claim: Claim, error: str, policy: RetryPolicy
) -> Result:
    """Schedule another attempt with backoff, or dead-letter when attempts run out."""
    values: dict[str, object] = {"last_error": error}
    status: Literal["deferred", "dead"]
    if claim.attempts >= policy.max_attempts:
        detail = f"Gave up after {claim.attempts} attempts: {error}"
        values |= {"status": "dead", "detail": detail, "processed_at": sa.func.now()}
        status = "dead"
    else:
        detail = error
        values["next_attempt_at"] = _lease(policy.delay(claim.attempts))
        status = "deferred"
    with engine.begin() as conn:
        released = conn.execute(
            sa.update(events)
            .where(
                events.c.event_id == claim.event_id,
                events.c.claim_token == claim.token,
                events.c.status == "pending",
            )
            .values(claim_token=None, claimed_until=None, **values)
            .returning(events.c.event_id)
        ).first()
    if released is None:
        return Result(claim.event_id, "lost_claim", attempts=claim.attempts)
    return Result(claim.event_id, status, detail=detail, attempts=claim.attempts)


def process_next(
    engine: sa.Engine,
    fetch: Fetch,
    lease_seconds: float = LEASE_SECONDS,
    policy: RetryPolicy = DEFAULT_POLICY,
) -> Result | None:
    claim = claim_next(engine, lease_seconds)
    if claim is None:
        return None
    if claim.attempts > policy.max_attempts:
        return retry_later(engine, claim, "previous attempts did not finish", policy)
    event = claim.payment
    try:
        record = fetch(event.payment_id)
    except PaymentNotFound:
        review = f"ERP has no record of {event.payment_id}"
        return complete(engine, claim, review=review)
    except ERPError as exc:
        return retry_later(engine, claim, str(exc), policy)
    differs = [f for f in COMPARED_FIELDS if getattr(record, f) != getattr(event, f)]
    if differs:
        detail = "Event differs from ERP record: " + ", ".join(differs)
        return complete(engine, claim, review=detail)
    return complete(engine, claim, payment=record)


def drain(
    engine: sa.Engine,
    fetch: Fetch,
    lease_seconds: float = LEASE_SECONDS,
    policy: RetryPolicy = DEFAULT_POLICY,
) -> list[Result]:
    """Process events until none is due and available to this worker."""
    results = []
    while (result := process_next(engine, fetch, lease_seconds, policy)) is not None:
        results.append(result)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--erp-port", type=int, default=8765)
    parser.add_argument("--lease", type=float, default=LEASE_SECONDS)
    parser.add_argument("--watch", action="store_true", help="Keep polling for events")
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--max-attempts", type=int, default=DEFAULT_POLICY.max_attempts)
    parser.add_argument(
        "--backoff", type=float, default=DEFAULT_POLICY.base_seconds, help="Seconds"
    )
    args = parser.parse_args(argv)
    numbers = (args.lease, args.interval, args.max_attempts, args.backoff)
    if not 1 <= args.erp_port <= 65535 or min(numbers) <= 0:
        parser.error("Port, lease, interval, attempts and backoff must be positive")
    policy = RetryPolicy(max_attempts=args.max_attempts, base_seconds=args.backoff)
    try:
        engine = ledger.database()
        with http.Client(
            base_url=f"http://127.0.0.1:{args.erp_port}", trust_env=False
        ) as api:

            def fetch(payment_id: str) -> Payment:
                return fetch_payment(api, payment_id)

            while True:
                for result in drain(engine, fetch, args.lease, policy):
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
