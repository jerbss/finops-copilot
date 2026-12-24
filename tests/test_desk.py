"""The full supervised flow: ask, pause, decide, resume. Real server and database."""

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from fakes import ScriptedModel, WordEmbedder

import access
import approvals
import ask
import demo
import demo_cases
import ledger
import llm
import mcp_server
import policy_index
from access import AccessDenied, Principal
from assistant import Plan
from desk import Desk, checkpoints
from explain import Draft
from policy_corpus import load_corpus

pytestmark = pytest.mark.skipif(
    os.getenv("FINOPS_TEST_DB") != "1",
    reason="Set FINOPS_TEST_DB=1 for PostgreSQL tests",
)
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
TICKET = "Open a ticket for INV-1053: no formal notice on record."
RECORD = "Is INV-1051 paid?"
FOLLOW_UP = "Open a ticket about it."


def plan(**changes: object) -> Plan:
    base = {
        "in_scope": True,
        "wants_ticket": False,
        "action": "none",
        "policy_question": None,
        "needs": ["invoice"],
    }
    return Plan.model_validate(base | changes)


PLANS = {
    TICKET: plan(wants_ticket=True),
    RECORD: plan(),
    FOLLOW_UP: plan(wants_ticket=True, needs=[]),
}
DRAFT = Draft(
    working="",
    supported=True,
    verdict="unclear",
    rules=[],
    answer="INV-1051 has BRL 200.00 outstanding.",
)


@pytest.fixture
def url(db: sa.Engine) -> Iterator[str]:
    with db.begin() as conn:
        demo_cases.seed(conn, NOW)
        conn.execute(
            sa.insert(ledger.reconciliation_runs).values(
                started_at=NOW, finished_at=NOW, status="completed"
            )
        )
    policy_index.index(db, load_corpus(), WordEmbedder())
    with demo.serve(mcp_server.create_app(db, clock=lambda: NOW)) as base:
        yield f"{base}/mcp"


def person(
    db: sa.Engine,
    name: str = "ana",
    role: access.Role = "analyst",
    customers: list[str] | None = None,
) -> Principal:
    token = access.issue(
        db,
        name=name,
        role=role,
        kind="person",
        customers=customers,
        now=NOW,
        lifetime=timedelta(days=1),
    )
    found = access.verify(db, token, NOW)
    assert found is not None
    return found


def desk(db: sa.Engine, url: str, who: Principal) -> Desk:
    """A new object each time, as if the program had been restarted."""
    return Desk(
        db,
        who,
        model=ScriptedModel(PLANS, DRAFT),
        mcp_url=url,
        embedder=WordEmbedder,
        clock=lambda: NOW,
    )


def tickets(db: sa.Engine) -> list[tuple[str, str]]:
    table = approvals.tickets.c
    with db.connect() as conn:
        rows = conn.execute(sa.select(table.invoice_id, table.approved_by))
        return [tuple(row) for row in rows]


def test_ticket_is_proposed_with_its_exact_text_and_nothing_is_created(
    db: sa.Engine, url: str
) -> None:
    with desk(db, url, person(db)) as ana:
        turn = ana.ask("s1", TICKET)
    assert turn.kind == "awaiting_approval"
    assert turn.request is not None
    assert turn.request["arguments"]["invoice_id"] == "INV-1053"
    summary = turn.request["arguments"]["summary"]
    assert "BRL 90.00 outstanding" in summary
    assert TICKET in summary
    assert tickets(db) == []


def test_approval_survives_a_restart_and_creates_one_ticket(
    db: sa.Engine, url: str
) -> None:
    who = person(db)
    with desk(db, url, who) as before:
        before.ask("s1", TICKET)
    with desk(db, url, who) as after:
        turn = after.decide("s1", approve=True)
        assert (turn.kind, turn.ticket_id) == ("done", "TKT-1")
        again = after.resume("s1")
        assert (again.kind, again.ticket_id) == ("done", "TKT-1")
    with desk(db, url, who) as later:
        assert later.resume("s1").ticket_id == "TKT-1"
    assert tickets(db) == [("INV-1053", "ana")]


def test_denial_creates_nothing_and_ends_the_request(db: sa.Engine, url: str) -> None:
    with desk(db, url, person(db)) as ana:
        ana.ask("s1", TICKET)
        turn = ana.decide("s1", approve=False)
        assert turn.kind == "cancelled"
        assert ana.resume("s1").kind == "cancelled"
        with pytest.raises(LookupError, match="waiting"):
            ana.decide("s1", approve=True)
    assert tickets(db) == []


def test_resuming_before_a_decision_keeps_waiting(db: sa.Engine, url: str) -> None:
    with desk(db, url, person(db)) as ana:
        ana.ask("s1", TICKET)
        assert ana.resume("s1").kind == "awaiting_approval"
        assert ana.decide("s1", approve=True).kind == "done"


def test_crash_after_creating_the_ticket_does_not_create_another(
    db: sa.Engine, url: str
) -> None:
    """The ticket exists, but the graph never recorded that it finished."""
    who = person(db)
    with desk(db, url, who) as ana:
        turn = ana.ask("s1", TICKET)
        assert turn.request is not None
        request_id = turn.request["request_id"]
        service = approvals.ActionService(db, who, lambda: NOW)
        service.decide(request_id, approve=True)
        service.create_ticket(request_id, **turn.request["arguments"])
        resumed = ana.resume("s1")
    assert (resumed.kind, resumed.ticket_id) == ("done", "TKT-1")
    assert len(tickets(db)) == 1


def test_new_question_abandons_the_pending_ticket(db: sa.Engine, url: str) -> None:
    with desk(db, url, person(db)) as ana:
        ana.ask("s1", TICKET)
        assert ana.ask("s1", RECORD).kind == "answer"
        with pytest.raises(LookupError, match="waiting"):
            ana.decide("s1", approve=True)
        assert ana.resume("s1").kind == "answer"
    assert tickets(db) == []


def test_follow_up_ticket_uses_the_invoice_of_the_session(
    db: sa.Engine, url: str
) -> None:
    with desk(db, url, person(db)) as ana:
        ana.ask("s1", RECORD)
        turn = ana.ask("s1", FOLLOW_UP)
    assert turn.request is not None
    assert turn.request["arguments"]["invoice_id"] == "INV-1051"


def test_people_do_not_share_sessions(db: sa.Engine, url: str) -> None:
    with desk(db, url, person(db, "ana")) as ana:
        ana.ask("s1", TICKET)
    with desk(db, url, person(db, "bia")) as bia:
        with pytest.raises(LookupError):
            bia.decide("s1", approve=True)
        assert bia.ask("s1", FOLLOW_UP).kind == "needs_input"


def test_assistant_sees_no_more_than_the_person(db: sa.Engine, url: str) -> None:
    limited = person(db, "sol", customers=["CUS-3"])
    with desk(db, url, limited) as sol:
        turn = sol.ask("s1", TICKET)
    assert turn.kind == "failed"
    assert any("does not cover INV-1053" in item for item in turn.missing)


def test_viewer_gets_a_refusal_instead_of_a_ticket(db: sa.Engine, url: str) -> None:
    with desk(db, url, person(db, "vera", "viewer")) as vera:
        turn = vera.ask("s1", TICKET)
    assert turn.kind == "failed"
    assert "viewer cannot use propose_ticket" in turn.message


def test_borrowed_access_ends_with_the_person_token(db: sa.Engine) -> None:
    who = person(db)
    borrowed = access.delegate(db, who, NOW)
    agent = access.verify(db, borrowed, NOW)
    assert agent is not None
    assert (agent.kind, agent.role, agent.customers) == ("agent", "analyst", None)
    assert agent.name == "assistant.ana"
    assert agent.owner_id == who.token_id
    access.revoke(db, who.token_id, NOW)
    assert access.verify(db, borrowed, NOW) is None


def test_agent_cannot_lend_its_access(db: sa.Engine) -> None:
    borrowed = access.verify(db, access.delegate(db, person(db), NOW), NOW)
    assert borrowed is not None
    with pytest.raises(AccessDenied, match="person"):
        access.delegate(db, borrowed, NOW)


def test_saved_sessions_never_contain_a_token(db: sa.Engine, url: str) -> None:
    with desk(db, url, person(db)) as ana:
        ana.ask("s1", TICKET)
    with db.connect() as conn:
        tables = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")
        saved = "".join(
            str(conn.execute(sa.text(f"SELECT * FROM {name}")).all()) for name in tables
        )
    assert "INV-1053" in saved
    assert "fin_" not in saved


def test_forgetting_a_session_removes_its_evidence(db: sa.Engine, url: str) -> None:
    with desk(db, url, person(db)) as ana:
        ana.ask("s1", RECORD)
        ana.forget("s1")
    with db.connect() as conn:
        assert conn.scalar(sa.text("SELECT count(*) FROM checkpoints")) == 0


def test_checkpoint_tables_can_be_prepared_twice(db: sa.Engine) -> None:
    for _ in range(2):
        with checkpoints(db) as saver:
            assert saver.get({"configurable": {"thread_id": "none"}}) is None


def test_cli_shows_the_ticket_then_waits_then_creates_it(
    db: sa.Engine,
    url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    token = access.issue(
        db,
        name="ana",
        role="analyst",
        kind="person",
        customers=None,
        now=NOW,
        lifetime=timedelta(hours=1),
    )
    monkeypatch.setenv("FINOPS_TOKEN", token)
    monkeypatch.setenv("FINOPS_MCP_URL", url)
    monkeypatch.setattr(ask, "_now", lambda: NOW)
    monkeypatch.setattr(ledger, "database", lambda: db)
    monkeypatch.setattr(llm, "from_env", lambda: ScriptedModel(PLANS, DRAFT))
    monkeypatch.setattr("builtins.input", lambda _: "later")
    assert ask.main([TICKET]) == 0
    shown = capsys.readouterr().out
    assert "BRL 90.00 outstanding" in shown
    assert "Records last matched the ERP" in shown
    assert tickets(db) == []
    monkeypatch.setattr("builtins.input", lambda _: "approve")
    assert ask.main(["--resume"]) == 0
    assert "Ticket TKT-1 was created for INV-1053" in capsys.readouterr().out
    assert tickets(db) == [("INV-1053", "ana")]
    assert ask.main(["--forget"]) == 0


def test_cli_refuses_an_agent_token(
    db: sa.Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FINOPS_TOKEN", access.delegate(db, person(db), NOW))
    monkeypatch.setattr(ask, "_now", lambda: NOW)
    monkeypatch.setattr(ledger, "database", lambda: db)
    assert ask.main(["anything"]) == 1
    assert "person token" in capsys.readouterr().err
