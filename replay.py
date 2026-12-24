"""List inbox events that need attention and requeue them with an audited reason.

Usage:
  python -m replay list
  python -m replay requeue EVT-901 --actor NAME --reason "why this is safe now"
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Literal

import sqlalchemy as sa
from dotenv import load_dotenv
from sqlalchemy.exc import SQLAlchemyError

import ledger

REPLAYABLE = ("dead", "needs_review")
ACTOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,38}")
EVENT_ID = re.compile(r"EVT-[0-9]+")
DETAIL_LIMIT = 200
Decision = Literal["requeued", "refused_unauthorized", "refused_status"]
events = ledger.inbox_events


def operators_from_env() -> frozenset[str]:
    """Local allow-list of operator names (FINOPS_OPERATORS, comma-separated)."""
    load_dotenv(Path(__file__).with_name(".env"))
    raw = os.getenv("FINOPS_OPERATORS", "")
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


def needing_attention(engine: sa.Engine) -> list[dict[str, object]]:
    query = (
        sa.select(
            events.c.event_id,
            events.c.payment_id,
            events.c.status,
            events.c.attempts,
            sa.func.coalesce(events.c.detail, events.c.last_error).label("detail"),
            events.c.received_at,
        )
        .where(events.c.status.in_(REPLAYABLE))
        .order_by(events.c.received_at, events.c.event_id)
    )
    with engine.connect() as conn:
        rows = conn.execute(query).all()
    return [
        {
            "event_id": row.event_id,
            "payment_id": row.payment_id,
            "status": row.status,
            "attempts": row.attempts,
            "detail": (row.detail or "")[:DETAIL_LIMIT],
            "received_at": row.received_at.isoformat(),
        }
        for row in rows
    ]


def requeue(
    engine: sa.Engine,
    event_id: str,
    *,
    actor: str,
    reason: str,
    operators: frozenset[str],
) -> Decision:
    """Return a dead or needs_review event to the queue. Always audited."""
    with engine.begin() as conn:
        return requeue_in(
            conn, event_id, actor=actor, reason=reason, operators=operators
        )


def requeue_in(
    conn: sa.Connection,
    event_id: str,
    *,
    actor: str,
    reason: str,
    operators: frozenset[str],
) -> Decision:
    """The same, inside the caller's transaction."""
    reason = reason.strip()
    if not EVENT_ID.fullmatch(event_id):
        raise ValueError("Invalid event ID: expected EVT- followed by digits")
    if not ACTOR.fullmatch(actor):
        raise ValueError("Invalid actor name")
    if not 3 <= len(reason) <= 500:
        raise ValueError("Give a reason between 3 and 500 characters")
    current = conn.execute(
        sa.select(
            events.c.status, events.c.attempts, events.c.detail, events.c.last_error
        )
        .where(events.c.event_id == event_id)
        .with_for_update()
    ).one_or_none()
    if current is None:
        raise LookupError(f"No inbox event {event_id}")
    decision: Decision
    if actor not in operators:
        decision = "refused_unauthorized"
    elif current.status not in REPLAYABLE:
        decision = "refused_status"
    else:
        decision = "requeued"
        conn.execute(
            sa.update(events)
            .where(events.c.event_id == event_id)
            .values(
                status="pending",
                attempts=0,
                next_attempt_at=None,
                claim_token=None,
                claimed_until=None,
                detail=None,
                processed_at=None,
            )
        )
    conn.execute(
        sa.insert(ledger.inbox_replays).values(
            event_id=event_id,
            actor=actor,
            reason=reason,
            decision=decision,
            previous_status=current.status,
            previous_attempts=current.attempts,
            previous_detail=current.detail or current.last_error,
        )
    )
    return decision


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="Show dead and needs_review events")
    requeue_parser = commands.add_parser("requeue", help="Requeue one event")
    requeue_parser.add_argument("event_id")
    requeue_parser.add_argument("--actor", required=True)
    requeue_parser.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    try:
        engine = ledger.database()
        if args.command == "list":
            items = needing_attention(engine)
            for item in items:
                print(json.dumps(item))
            if not items:
                print("No events need attention", file=sys.stderr)
            return 0
        decision = requeue(
            engine,
            args.event_id,
            actor=args.actor,
            reason=args.reason,
            operators=operators_from_env(),
        )
    except (ValueError, LookupError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print(
            "Database operation failed. Check PostgreSQL and migrations.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps({"event_id": args.event_id, "decision": decision}))
    return 0 if decision == "requeued" else 2


if __name__ == "__main__":
    raise SystemExit(main())
