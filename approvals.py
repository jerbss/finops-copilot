"""Writes that need a person: propose, decide, then execute exactly once.

Usage (with your own person token in FINOPS_TOKEN, or typed when asked):
  python -m approvals list
  python -m approvals approve REQ-0123456789abcdef
  python -m approvals deny REQ-0123456789abcdef

An agent can propose and execute, but never decide. An approval is valid for one
caller, one action and the exact arguments shown to the person, for ten minutes.
See docs/adr/0010-human-approval.md.
"""

import argparse
import getpass
import hashlib
import json
import os
import secrets
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError

import ledger
import replay
from access import AccessDenied, Principal, verify
from invoice_case import InvoiceNotFound

REQUEST_LASTS = timedelta(hours=1)
APPROVAL_LASTS = timedelta(minutes=10)
Action = Literal["create_ticket", "replay_event"]
Status = Literal["pending", "approved", "denied", "executed"]
PROPOSE = {"create_ticket": "propose_ticket", "replay_event": "propose_event_replay"}
APPROVE = {"create_ticket": "approve_ticket", "replay_event": "approve_event_replay"}

action_requests = sa.Table(
    "action_requests",
    ledger.metadata,
    sa.Column("request_id", sa.Text, primary_key=True),
    sa.Column("action", sa.Text, nullable=False),
    sa.Column("arguments", JSONB, nullable=False),
    sa.Column("arguments_hash", sa.Text, nullable=False),
    sa.Column("requested_by", sa.Text, nullable=False),
    sa.Column(
        "requested_token", sa.ForeignKey("access_tokens.token_id"), nullable=False
    ),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("decided_by", sa.Text),
    sa.Column("decided_at", sa.DateTime(timezone=True)),
    sa.Column("outcome", sa.Text),
    sa.CheckConstraint(
        "action IN ('create_ticket', 'replay_event')", name="request_action_known"
    ),
    sa.CheckConstraint(
        "status IN ('pending', 'approved', 'denied', 'executed')",
        name="request_status_known",
    ),
    sa.CheckConstraint(
        "(status = 'pending') = (decided_by IS NULL)", name="request_decision_named"
    ),
)

tickets = sa.Table(
    "tickets",
    ledger.metadata,
    sa.Column("ticket_number", sa.BigInteger, sa.Identity(), primary_key=True),
    # The database itself refuses a second ticket for the same approval.
    sa.Column(
        "request_id", sa.ForeignKey("action_requests.request_id"), nullable=False
    ),
    sa.Column(
        "invoice_id", sa.ForeignKey("invoices.invoice_id"), nullable=False, index=True
    ),
    sa.Column("summary", sa.Text, nullable=False),
    sa.Column("created_by", sa.Text, nullable=False),
    sa.Column("approved_by", sa.Text, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.UniqueConstraint("request_id", name="ticket_per_request"),
)

action_audit = sa.Table(
    "action_audit",
    ledger.metadata,
    sa.Column("audit_id", sa.BigInteger, sa.Identity(), primary_key=True),
    sa.Column("at", sa.DateTime(timezone=True), nullable=False),
    # Correlates every step of one request. Not a foreign key: attempts against
    # an unknown request are recorded too.
    sa.Column("request_id", sa.Text, nullable=False, index=True),
    sa.Column("actor", sa.Text, nullable=False),
    sa.Column("role", sa.Text, nullable=False),
    sa.Column("event", sa.Text, nullable=False),
    sa.Column("arguments_hash", sa.Text),
    sa.Column("detail", sa.Text),
    sa.CheckConstraint(
        "event IN ('proposed', 'approved', 'denied', 'executed', 'refused')",
        name="audit_event_known",
    ),
)


class ApprovalError(RuntimeError):
    """The request cannot be decided or executed as asked."""


@dataclass(frozen=True)
class ActionRequest:
    request_id: str
    action: Action
    arguments: dict[str, str]
    requested_by: str
    status: Status
    expires_at: datetime
    decided_by: str | None
    outcome: str | None


@dataclass(frozen=True)
class TicketCreated:
    ticket_id: str
    invoice_id: str
    approved_by: str


@dataclass(frozen=True)
class EventReplayed:
    event_id: str
    approved_by: str


def _hash(action: str, arguments: dict[str, str]) -> str:
    canonical = json.dumps([action, arguments], sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _view(row: sa.Row[tuple[object, ...]]) -> ActionRequest:
    return ActionRequest(
        request_id=row.request_id,
        action=row.action,
        arguments=row.arguments,
        requested_by=row.requested_by,
        status=row.status,
        expires_at=row.expires_at,
        decided_by=row.decided_by,
        outcome=row.outcome,
    )


def _close(conn: sa.Connection, request_id: str, outcome: str) -> None:
    conn.execute(
        sa.update(action_requests)
        .where(action_requests.c.request_id == request_id)
        .values(status="executed", outcome=outcome)
    )


class ActionService:
    def __init__(
        self, engine: sa.Engine, principal: Principal, clock: Callable[[], datetime]
    ) -> None:
        self._engine = engine
        self._me = principal
        self._clock = clock

    # Propose -----------------------------------------------------------------

    def propose_ticket(self, invoice_id: str, summary: str) -> ActionRequest:
        if not 10 <= len(summary.strip()) or len(summary) > 500:
            raise ValueError("Write a summary between 10 and 500 characters")
        return self._propose(
            "create_ticket", {"invoice_id": invoice_id, "summary": summary}
        )

    def propose_replay(self, event_id: str, reason: str) -> ActionRequest:
        if not 3 <= len(reason.strip()) or len(reason) > 500:
            raise ValueError("Give a reason between 3 and 500 characters")
        return self._propose("replay_event", {"event_id": event_id, "reason": reason})

    def _propose(self, action: Action, arguments: dict[str, str]) -> ActionRequest:
        self._me.require(PROPOSE[action])
        now = self._clock()
        digest = _hash(action, arguments)
        with self._engine.begin() as conn:
            self._check_scope(conn, action, arguments)
            row = conn.execute(
                sa.insert(action_requests)
                .values(
                    request_id=f"REQ-{secrets.token_hex(8)}",
                    action=action,
                    arguments=arguments,
                    arguments_hash=digest,
                    requested_by=self._me.name,
                    requested_token=self._me.token_id,
                    status="pending",
                    created_at=now,
                    expires_at=now + REQUEST_LASTS,
                )
                .returning(action_requests)
            ).one()
            self._audit(conn, row.request_id, "proposed", digest)
        return _view(row)

    # Decide ------------------------------------------------------------------

    def decide(self, request_id: str, *, approve: bool) -> ActionRequest:
        """Only a person may decide, with the role and customer scope it needs."""
        with self._recording_refusals(request_id, None), self._engine.begin() as conn:
            row = self._lock(conn, request_id)
            self._check_can_decide(conn, row)
            now = self._clock()
            if row.status != "pending":
                raise ApprovalError(f"This request was already {row.status}")
            if now > row.expires_at:
                raise ApprovalError("This request expired: ask for a new one")
            status = "approved" if approve else "denied"
            changed = conn.execute(
                sa.update(action_requests)
                .where(action_requests.c.request_id == request_id)
                .values(
                    status=status,
                    decided_by=self._me.name,
                    decided_at=now,
                    expires_at=now + APPROVAL_LASTS,
                )
                .returning(action_requests)
            ).one()
            self._audit(conn, request_id, status, row.arguments_hash)
        return _view(changed)

    def _check_can_decide(
        self, conn: sa.Connection, row: sa.Row[tuple[object, ...]]
    ) -> None:
        if self._me.kind != "person":
            raise AccessDenied("Access denied: only a person can decide a request")
        self._me.require(APPROVE[row.action])
        self._check_scope(conn, row.action, row.arguments)

    def waiting(self) -> list[ActionRequest]:
        """Open requests this caller could decide."""
        table = action_requests.c
        found = []
        with self._engine.connect() as conn:
            for row in conn.execute(
                sa.select(action_requests)
                .where(table.status == "pending", table.expires_at >= self._clock())
                .order_by(table.created_at, table.request_id)
            ).all():
                try:
                    self._check_can_decide(conn, row)
                except (AccessDenied, LookupError):
                    continue
                found.append(_view(row))
        return found

    def get(self, request_id: str) -> ActionRequest:
        """Visible to the caller who asked and to anyone who could decide it."""
        with self._engine.connect() as conn:
            row = conn.execute(
                sa.select(action_requests).where(
                    action_requests.c.request_id == request_id
                )
            ).one_or_none()
            if row is None:
                raise ApprovalError(f"No request {request_id}")
            if row.requested_token != self._me.token_id:
                self._check_can_decide(conn, row)
        return _view(row)

    # Execute -----------------------------------------------------------------

    def create_ticket(
        self, request_id: str, invoice_id: str, summary: str
    ) -> TicketCreated:
        arguments = {"invoice_id": invoice_id, "summary": summary}

        def effect(conn: sa.Connection, approver: str) -> tuple[str, TicketCreated]:
            number = conn.execute(
                sa.insert(tickets)
                .values(
                    request_id=request_id,
                    invoice_id=invoice_id,
                    summary=summary,
                    created_by=self._me.name,
                    approved_by=approver,
                    created_at=self._clock(),
                )
                .returning(tickets.c.ticket_number)
            ).scalar_one()
            ticket_id = f"TKT-{number}"
            return ticket_id, TicketCreated(ticket_id, invoice_id, approver)

        return self._execute(request_id, "create_ticket", arguments, effect)

    def replay_event(
        self, request_id: str, event_id: str, reason: str
    ) -> EventReplayed:
        arguments = {"event_id": event_id, "reason": reason}

        def effect(conn: sa.Connection, approver: str) -> tuple[str, EventReplayed]:
            # The approver's role was checked when deciding, so the approver is
            # the accountable operator in the replay audit.
            decision = replay.requeue_in(
                conn,
                event_id,
                actor=approver,
                reason=reason,
                operators=frozenset({approver}),
            )
            if decision != "requeued":
                raise ApprovalError(f"{event_id} is finished and cannot be replayed")
            return event_id, EventReplayed(event_id, approver)

        return self._execute(request_id, "replay_event", arguments, effect)

    def _execute[T](
        self,
        request_id: str,
        action: Action,
        arguments: dict[str, str],
        effect: Callable[[sa.Connection, str], tuple[str, T]],
    ) -> T:
        """The effect and the used approval commit together, or not at all."""
        digest = _hash(action, arguments)
        with self._recording_refusals(request_id, digest), self._engine.begin() as conn:
            self._me.require(action)
            row = self._lock(conn, request_id)
            if row.requested_token != self._me.token_id:
                raise ApprovalError("This approval belongs to another caller")
            if row.status == "executed":
                raise ApprovalError(f"This approval was already used: {row.outcome}")
            if row.status == "denied":
                raise ApprovalError("This request was denied")
            if row.status != "approved":
                raise ApprovalError("This request is not approved yet")
            if self._clock() > row.expires_at:
                raise ApprovalError("This approval expired: ask for a new one")
            if digest != row.arguments_hash:
                raise ApprovalError("The arguments differ from the approved request")
            self._check_scope(conn, action, arguments)
            outcome, result = effect(conn, row.decided_by)
            _close(conn, request_id, outcome)
            self._audit(conn, request_id, "executed", digest, outcome)
        return result

    # Shared ------------------------------------------------------------------

    def _lock(self, conn: sa.Connection, request_id: str) -> sa.Row[tuple[object, ...]]:
        row = conn.execute(
            sa.select(action_requests)
            .where(action_requests.c.request_id == request_id)
            .with_for_update()
        ).one_or_none()
        if row is None:
            raise ApprovalError(f"No request {request_id}")
        return row

    def _check_scope(
        self, conn: sa.Connection, action: str, arguments: dict[str, str]
    ) -> None:
        inbox, invoices = ledger.inbox_events.c, ledger.invoices.c
        if action == "replay_event":
            subject = arguments["event_id"]
            invoice_id = conn.scalar(
                sa.select(inbox.payload["invoice_id"].astext).where(
                    inbox.event_id == subject
                )
            )
        else:
            subject = invoice_id = arguments["invoice_id"]
        customer_id = conn.scalar(
            sa.select(invoices.customer_id).where(invoices.invoice_id == invoice_id)
        )
        if self._me.customers is not None:
            if customer_id is None or not self._me.covers(customer_id):
                raise AccessDenied(
                    f"Access denied: this token does not cover {subject}"
                )
        elif action == "create_ticket" and customer_id is None:
            raise InvoiceNotFound(f"No invoice {subject}")
        elif invoice_id is None:
            raise LookupError(f"No inbox event {subject}")

    def _audit(
        self,
        conn: sa.Connection,
        request_id: str,
        event: str,
        arguments_hash: str | None,
        detail: str | None = None,
    ) -> None:
        conn.execute(
            sa.insert(action_audit).values(
                at=self._clock(),
                request_id=request_id,
                actor=self._me.name,
                role=self._me.role,
                event=event,
                arguments_hash=arguments_hash,
                detail=detail,
            )
        )

    @contextmanager
    def _recording_refusals(
        self, request_id: str, arguments_hash: str | None
    ) -> Iterator[None]:
        """Audit a refusal in its own transaction, after the main one rolled back."""
        try:
            yield
        except (ApprovalError, AccessDenied) as exc:
            with self._engine.begin() as conn:
                self._audit(conn, request_id[:64], "refused", arguments_hash, str(exc))
            raise


def _now() -> datetime:
    return datetime.now(UTC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="Requests waiting for a decision you may take")
    for name in ("approve", "deny"):
        commands.add_parser(name).add_argument("request_id")
    args = parser.parse_args(argv)
    try:
        engine = ledger.database()
        token = os.getenv("FINOPS_TOKEN") or getpass.getpass("Your token: ")
        principal = verify(engine, token, _now())
        if principal is None:
            print("This token is not valid", file=sys.stderr)
            return 1
        service = ActionService(engine, principal, _now)
        if args.command == "list":
            for request in service.waiting():
                print(request.request_id, request.action, json.dumps(request.arguments))
            return 0
        request = service.get(args.request_id)
        print(f"{request.requested_by} asks to {request.action} with exactly:")
        for key, value in request.arguments.items():
            print(f"  {key}: {json.dumps(value)}")
        approve = args.command == "approve"
        if approve and input("Type yes to approve: ").strip().lower() != "yes":
            print("Nothing was approved")
            return 2
        print(service.decide(args.request_id, approve=approve).status)
    except (ApprovalError, AccessDenied, LookupError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print(
            "Database operation failed. Check PostgreSQL and migrations.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
