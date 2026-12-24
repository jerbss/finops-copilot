"""The assistant against the real MCP server and policy index."""

import os
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

import pytest
import sqlalchemy as sa
from fakes import ScriptedModel, WordEmbedder

import access
import demo
import demo_cases
import ledger
import mcp_server
import policy_index
from assistant import Assistant, Plan, ToolRefused, ToolUnavailable
from connectors import IndexedPolicies, McpTools
from policy_corpus import load_corpus

pytestmark = pytest.mark.skipif(
    os.getenv("FINOPS_TEST_DB") != "1",
    reason="Set FINOPS_TEST_DB=1 for PostgreSQL tests",
)
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


@pytest.fixture
def url(db: sa.Engine) -> Iterator[str]:
    with db.begin() as conn:
        demo_cases.seed(conn, NOW)
        conn.execute(
            sa.insert(ledger.reconciliation_runs).values(
                started_at=NOW, finished_at=NOW, status="completed"
            )
        )
    with demo.serve(mcp_server.create_app(db, clock=lambda: NOW)) as base:
        yield f"{base}/mcp"


def agent(db: sa.Engine, role: access.Role = "analyst") -> str:
    return access.issue(
        db,
        name="assistant",
        role=role,
        kind="agent",
        customers=None,
        now=NOW,
        lifetime=timedelta(hours=1),
    )


def test_mixed_question_combines_records_and_dated_policies(
    db: sa.Engine, url: str
) -> None:
    embedder = WordEmbedder()
    policy_index.index(db, load_corpus(), embedder)
    question = "Can we send another reminder for INV-1053?"
    plan = Plan(
        in_scope=True,
        asks_permission=True,
        needs=["invoice"],
        policy_question="How often can follow-up reminders be sent?",
    )
    helper = Assistant(
        ScriptedModel({question: plan}),
        McpTools(url, agent(db)),
        IndexedPolicies(db, lambda: embedder),
        today=lambda: date(2026, 12, 1),
    )
    turn = helper.ask("s1", question)
    assert (turn.kind, turn.route, turn.missing) == ("answer", "mixed", [])
    assert turn.evidence["get_invoice"]["confirmed_outstanding_minor"] == 9000
    assert len(turn.evidence["get_contact_history"]["contacts"]) == 2
    sections = {
        (s["section_id"], s["version"]) for s in turn.evidence["search_policies"]
    }
    assert ("COL-2", 2) in sections
    assert ("COL-2", 1) not in sections


def test_server_refusal_keeps_its_reason(db: sa.Engine, url: str) -> None:
    tools = McpTools(url, agent(db, "viewer"))
    with pytest.raises(ToolRefused, match="^Access denied: viewer cannot"):
        tools.call("get_contact_history", {"invoice_id": "INV-1053"})
    with pytest.raises(ToolRefused, match="^No invoice INV-9999"):
        tools.call("get_invoice", {"invoice_id": "INV-9999"})


def test_invalid_token_and_missing_server_are_no_answer(url: str) -> None:
    for tools in (McpTools(url, "wrong"), McpTools("http://127.0.0.1:9/mcp", "x")):
        with pytest.raises(ToolUnavailable):
            tools.call("get_sync_health", {})


def test_missing_policy_index_is_no_answer(db: sa.Engine) -> None:
    policies = IndexedPolicies(db, WordEmbedder)
    with pytest.raises(ToolUnavailable, match="policy index"):
        policies.find("reminders", date(2026, 12, 1))
