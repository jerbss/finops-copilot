"""Writes need a person's approval, for the exact request, exactly once."""

import json
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
import sqlalchemy as sa

import access
import approvals
import demo_cases
import ledger
from access import AccessDenied, Principal
from approvals import ActionService, ApprovalError

pytestmark = pytest.mark.skipif(
    os.getenv("FINOPS_TEST_DB") != "1",
    reason="Set FINOPS_TEST_DB=1 for PostgreSQL tests",
)
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
SUMMARY = "Customer says INV-1052 was paid. Compare PAY-780 with the ledger."


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def cases(db: sa.Engine) -> sa.Engine:
    with db.begin() as conn:
        demo_cases.seed(conn, NOW)
        conn.execute(
            sa.insert(ledger.inbox_events).values(
                event_id="EVT-990",
                event_type="payment.received.v1",
                payment_id="PAY-780",
                payload={"invoice_id": "INV-1052"},
                status="dead",
                attempts=5,
                detail="Gave up after 5 attempts: ERP returned HTTP 503",
            )
        )
    return db


def principal(
    db: sa.Engine,
    name: str,
    role: access.Role = "analyst",
    kind: access.Kind = "person",
    customers: list[str] | None = None,
) -> Principal:
    token = access.issue(
        db,
        name=name,
        role=role,
        kind=kind,
        customers=customers,
        now=NOW,
        lifetime=timedelta(days=1),
    )
    found = access.verify(db, token, NOW)
    assert found is not None
    return found


@pytest.fixture
def agent(cases: sa.Engine, clock: Clock) -> ActionService:
    return ActionService(cases, principal(cases, "assistant", kind="agent"), clock)


@pytest.fixture
def ana(cases: sa.Engine, clock: Clock) -> ActionService:
    return ActionService(cases, principal(cases, "ana"), clock)


def tickets(db: sa.Engine) -> list[tuple[str, str, str]]:
    table = approvals.tickets.c
    with db.connect() as conn:
        rows = conn.execute(
            sa.select(table.invoice_id, table.created_by, table.approved_by)
        )
        return [tuple(row) for row in rows]


def trail(db: sa.Engine) -> list[tuple[str, str]]:
    table = approvals.action_audit.c
    with db.connect() as conn:
        rows = conn.execute(
            sa.select(table.actor, table.event).order_by(table.audit_id)
        )
        return [tuple(row) for row in rows]


def test_approved_ticket_is_created_with_both_names(
    cases: sa.Engine, agent: ActionService, ana: ActionService
) -> None:
    request = agent.propose_ticket("INV-1052", SUMMARY)
    assert request.status == "pending"
    assert request.arguments == {"invoice_id": "INV-1052", "summary": SUMMARY}
    assert tickets(cases) == []
    ana.decide(request.request_id, approve=True)
    assert tickets(cases) == []
    created = agent.create_ticket(request.request_id, "INV-1052", SUMMARY)
    assert created.ticket_id == "TKT-1"
    assert tickets(cases) == [("INV-1052", "assistant", "ana")]
    assert trail(cases) == [
        ("assistant", "proposed"),
        ("ana", "approved"),
        ("assistant", "executed"),
    ]


def test_ticket_without_approval_is_refused(
    cases: sa.Engine, agent: ActionService
) -> None:
    request = agent.propose_ticket("INV-1052", SUMMARY)
    with pytest.raises(ApprovalError, match="not approved"):
        agent.create_ticket(request.request_id, "INV-1052", SUMMARY)
    assert tickets(cases) == []
    assert trail(cases)[-1] == ("assistant", "refused")


def test_denied_request_can_never_be_executed(
    cases: sa.Engine, agent: ActionService, ana: ActionService
) -> None:
    request = agent.propose_ticket("INV-1052", SUMMARY)
    assert ana.decide(request.request_id, approve=False).status == "denied"
    with pytest.raises(ApprovalError, match="denied"):
        agent.create_ticket(request.request_id, "INV-1052", SUMMARY)
    with pytest.raises(ApprovalError, match="denied"):
        ana.decide(request.request_id, approve=True)
    assert tickets(cases) == []


@pytest.mark.parametrize("role", ["analyst", "admin"])
def test_agent_token_cannot_approve(
    cases: sa.Engine, clock: Clock, agent: ActionService, role: access.Role
) -> None:
    request = agent.propose_ticket("INV-1052", SUMMARY)
    other = ActionService(cases, principal(cases, "robot", role, "agent"), clock)
    for service in (agent, other):
        with pytest.raises(AccessDenied, match="person"):
            service.decide(request.request_id, approve=True)
    assert agent.get(request.request_id).status == "pending"


@pytest.mark.parametrize(
    ("invoice_id", "summary"),
    [("INV-1053", SUMMARY), ("INV-1052", SUMMARY + " Refund it too.")],
    ids=["other-invoice", "changed-text"],
)
def test_changed_arguments_are_refused(
    cases: sa.Engine,
    agent: ActionService,
    ana: ActionService,
    invoice_id: str,
    summary: str,
) -> None:
    request = agent.propose_ticket("INV-1052", SUMMARY)
    ana.decide(request.request_id, approve=True)
    with pytest.raises(ApprovalError, match="differ"):
        agent.create_ticket(request.request_id, invoice_id, summary)
    assert tickets(cases) == []
    agent.create_ticket(request.request_id, "INV-1052", SUMMARY)
    assert len(tickets(cases)) == 1


def test_approval_belongs_to_whoever_asked(
    cases: sa.Engine, clock: Clock, agent: ActionService, ana: ActionService
) -> None:
    request = agent.propose_ticket("INV-1052", SUMMARY)
    ana.decide(request.request_id, approve=True)
    # Same name, different token: the name alone must not be enough.
    twin = ActionService(cases, principal(cases, "assistant", kind="agent"), clock)
    with pytest.raises(ApprovalError, match="another caller"):
        twin.create_ticket(request.request_id, "INV-1052", SUMMARY)
    assert tickets(cases) == []


def test_approval_expires(
    cases: sa.Engine, clock: Clock, agent: ActionService, ana: ActionService
) -> None:
    request = agent.propose_ticket("INV-1052", SUMMARY)
    ana.decide(request.request_id, approve=True)
    clock.now += approvals.APPROVAL_LASTS + timedelta(seconds=1)
    with pytest.raises(ApprovalError, match="expired"):
        agent.create_ticket(request.request_id, "INV-1052", SUMMARY)
    assert tickets(cases) == []


def test_old_request_cannot_be_approved(
    clock: Clock, agent: ActionService, ana: ActionService
) -> None:
    request = agent.propose_ticket("INV-1052", SUMMARY)
    clock.now += approvals.REQUEST_LASTS + timedelta(seconds=1)
    with pytest.raises(ApprovalError, match="expired"):
        ana.decide(request.request_id, approve=True)


def test_repeated_use_is_refused_and_names_the_ticket(
    cases: sa.Engine, agent: ActionService, ana: ActionService
) -> None:
    request = agent.propose_ticket("INV-1052", SUMMARY)
    ana.decide(request.request_id, approve=True)
    agent.create_ticket(request.request_id, "INV-1052", SUMMARY)
    with pytest.raises(ApprovalError, match="already used.*TKT-1"):
        agent.create_ticket(request.request_id, "INV-1052", SUMMARY)
    assert len(tickets(cases)) == 1


def test_concurrent_use_creates_one_ticket(
    cases: sa.Engine, agent: ActionService, ana: ActionService
) -> None:
    request = agent.propose_ticket("INV-1052", SUMMARY)
    ana.decide(request.request_id, approve=True)
    start = Barrier(4, timeout=10)

    def run(_: int) -> str:
        start.wait()
        try:
            return agent.create_ticket(
                request.request_id, "INV-1052", SUMMARY
            ).ticket_id
        except ApprovalError:
            return "refused"

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = sorted(pool.map(run, range(4)))
    assert results == ["TKT-1", "refused", "refused", "refused"]
    assert len(tickets(cases)) == 1


def test_failure_while_creating_leaves_the_approval_usable(
    cases: sa.Engine,
    agent: ActionService,
    ana: ActionService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = agent.propose_ticket("INV-1052", SUMMARY)
    ana.decide(request.request_id, approve=True)

    def crash(*args: object) -> None:
        raise RuntimeError("stopped")

    monkeypatch.setattr(approvals, "_close", crash)
    with pytest.raises(RuntimeError, match="stopped"):
        agent.create_ticket(request.request_id, "INV-1052", SUMMARY)
    assert tickets(cases) == []
    monkeypatch.undo()
    agent.create_ticket(request.request_id, "INV-1052", SUMMARY)
    assert len(tickets(cases)) == 1


def test_viewer_and_out_of_scope_callers_cannot_propose(
    cases: sa.Engine, clock: Clock
) -> None:
    viewer = ActionService(cases, principal(cases, "vera", "viewer"), clock)
    scoped = ActionService(cases, principal(cases, "sol", customers=["CUS-2"]), clock)
    for service in (viewer, scoped):
        with pytest.raises(AccessDenied):
            service.propose_ticket("INV-1052", SUMMARY)


def test_approver_must_cover_the_customer(
    cases: sa.Engine, clock: Clock, agent: ActionService
) -> None:
    request = agent.propose_ticket("INV-1052", SUMMARY)
    scoped = ActionService(cases, principal(cases, "sol", customers=["CUS-2"]), clock)
    with pytest.raises(AccessDenied, match="does not cover"):
        scoped.decide(request.request_id, approve=True)


REASON = "ERP restored after the outage"


def test_replay_needs_admins_on_both_sides(
    cases: sa.Engine, clock: Clock, agent: ActionService, ana: ActionService
) -> None:
    with pytest.raises(AccessDenied, match="analyst cannot"):
        agent.propose_replay("EVT-990", REASON)
    robot = ActionService(cases, principal(cases, "ops-bot", "admin", "agent"), clock)
    request = robot.propose_replay("EVT-990", REASON)
    with pytest.raises(AccessDenied, match="analyst cannot"):
        ana.decide(request.request_id, approve=True)
    root = ActionService(cases, principal(cases, "root", "admin"), clock)
    root.decide(request.request_id, approve=True)
    assert (
        robot.replay_event(request.request_id, "EVT-990", REASON).event_id == "EVT-990"
    )
    replays = ledger.inbox_replays.c
    with cases.connect() as conn:
        status = conn.scalar(sa.select(ledger.inbox_events.c.status))
        audit = conn.execute(
            sa.select(replays.actor, replays.reason, replays.decision)
        ).all()
    assert status == "pending"
    assert [tuple(row) for row in audit] == [("root", REASON, "requeued")]


def test_replay_of_a_finished_event_keeps_nothing(
    cases: sa.Engine, clock: Clock
) -> None:
    root = ActionService(cases, principal(cases, "root", "admin"), clock)
    request = root.propose_replay("EVT-990", REASON)
    root.decide(request.request_id, approve=True)
    with cases.begin() as conn:
        conn.execute(
            sa.update(ledger.inbox_events).values(
                status="processed", outcome="inserted"
            )
        )
    with pytest.raises(ApprovalError, match="cannot be replayed"):
        root.replay_event(request.request_id, "EVT-990", REASON)
    with cases.connect() as conn:
        assert conn.scalar(sa.select(ledger.inbox_events.c.status)) == "processed"


def test_approval_for_one_action_does_not_open_another(
    cases: sa.Engine, clock: Clock
) -> None:
    root = ActionService(cases, principal(cases, "root", "admin"), clock)
    request = root.propose_ticket("INV-1052", SUMMARY)
    root.decide(request.request_id, approve=True)
    with pytest.raises(ApprovalError, match="differ"):
        root.replay_event(request.request_id, "EVT-990", REASON)


def test_audit_refers_to_arguments_without_copying_them(
    cases: sa.Engine, agent: ActionService, ana: ActionService
) -> None:
    request = agent.propose_ticket("INV-1052", SUMMARY)
    ana.decide(request.request_id, approve=True)
    agent.create_ticket(request.request_id, "INV-1052", SUMMARY)
    with cases.connect() as conn:
        rows = conn.execute(sa.select(approvals.action_audit)).all()
    assert SUMMARY not in str(rows)
    assert {row.request_id for row in rows} == {request.request_id}
    assert len({row.arguments_hash for row in rows}) == 1


def test_audit_cannot_be_rewritten(cases: sa.Engine, agent: ActionService) -> None:
    agent.propose_ticket("INV-1052", SUMMARY)
    table = approvals.action_audit
    for statement in (sa.delete(table), sa.update(table).values(actor="x")):
        with pytest.raises(sa.exc.DBAPIError, match="append-only"), cases.begin() as c:
            c.execute(statement)


@pytest.mark.parametrize("summary", ["short", " " * 40, "x" * 501])
def test_unusable_summaries_are_rejected(agent: ActionService, summary: str) -> None:
    with pytest.raises(ValueError, match="between 10 and 500"):
        agent.propose_ticket("INV-1052", summary)


def test_cli_shows_the_exact_request_before_asking(
    cases: sa.Engine,
    agent: ActionService,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    request = agent.propose_ticket("INV-1052", SUMMARY)
    token = access.issue(
        cases,
        name="ana",
        role="analyst",
        kind="person",
        customers=None,
        now=datetime.now(UTC),
        lifetime=timedelta(hours=1),
    )
    monkeypatch.setattr(ledger, "database", lambda: cases)
    monkeypatch.setattr(approvals, "_now", lambda: NOW)
    monkeypatch.setenv("FINOPS_TOKEN", token)
    answers: list[Callable[[str], str]] = [lambda _: "no", lambda _: "yes"]
    monkeypatch.setattr("builtins.input", answers[0])
    assert approvals.main(["approve", request.request_id]) == 2
    assert json.dumps(SUMMARY) in capsys.readouterr().out
    assert agent.get(request.request_id).status == "pending"
    monkeypatch.setattr("builtins.input", answers[1])
    assert approvals.main(["approve", request.request_id]) == 0
    assert agent.get(request.request_id).status == "approved"
