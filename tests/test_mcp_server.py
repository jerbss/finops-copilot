"""MCP read tools over real HTTP: identity, roles, customer scope and validation."""

import os
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import httpx2 as http
import pytest
import sqlalchemy as sa
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

import access
import demo
import demo_cases
import ledger
import mcp_server
from approvals import ActionService

pytestmark = pytest.mark.skipif(
    os.getenv("FINOPS_TEST_DB") != "1",
    reason="Set FINOPS_TEST_DB=1 for PostgreSQL tests",
)
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


@pytest.fixture
def server(db: sa.Engine) -> Iterator[str]:
    with db.begin() as conn:
        demo_cases.seed(conn, NOW)
        conn.execute(
            sa.insert(ledger.reconciliation_runs).values(
                started_at=NOW, finished_at=NOW, status="completed"
            )
        )
    app = mcp_server.create_app(db, clock=lambda: NOW)
    with demo.serve(app) as url:
        yield f"{url}/mcp"


def token(
    db: sa.Engine,
    role: access.Role = "analyst",
    customers: list[str] | None = None,
    lifetime: timedelta = timedelta(hours=1),
) -> str:
    return access.issue(
        db,
        name=f"test-{role}",
        role=role,
        kind="agent",
        customers=customers,
        now=NOW,
        lifetime=lifetime,
    )


def connected[T](url: str, bearer: str, use: Callable[[Client], Awaitable[T]]) -> T:
    async def go() -> T:
        headers = {"Authorization": f"Bearer {bearer}"}
        async with http.AsyncClient(headers=headers, trust_env=False) as web:
            transport = streamable_http_client(url, http_client=web)
            async with Client(transport) as client:
                return await use(client)

    return anyio.run(go)


def call(url: str, bearer: str, tool: str, **arguments: object) -> tuple[bool, Any]:
    """Returns (refused, structured content or error text)."""

    async def use(client: Client) -> tuple[bool, Any]:
        result = await client.call_tool(tool, dict(arguments))
        if result.is_error:
            return True, " ".join(getattr(c, "text", "") for c in result.content)
        return False, result.structured_content

    return connected(url, bearer, use)


def test_analyst_reads_a_disputed_invoice(db: sa.Engine, server: str) -> None:
    refused, case = call(server, token(db), "get_invoice", invoice_id="INV-1052")
    assert not refused
    assert (case["customer_id"], case["status"]) == ("CUS-3", "overdue")
    assert case["confirmed_outstanding_minor"] == 18000
    assert "already paid" in case["dispute"]["reason"]


def test_unknown_balance_reaches_the_client_as_null(db: sa.Engine, server: str) -> None:
    with db.begin() as conn:
        conn.execute(sa.delete(ledger.reconciliation_runs))
    _, case = call(server, token(db), "get_invoice", invoice_id="INV-1053")
    assert case["confirmed_outstanding_minor"] is None
    assert case["reasons"] == ["never_synced"]


def test_customer_and_histories_are_separate_lookups(
    db: sa.Engine, server: str
) -> None:
    analyst = token(db)
    _, customer = call(server, analyst, "get_customer", customer_id="CUS-2")
    assert [i["invoice_id"] for i in customer["invoices"]] == ["INV-1051", "INV-1053"]
    _, payments = call(server, analyst, "get_payment_history", invoice_id="INV-1053")
    assert payments["payments"] == []
    assert payments["sync"]["state"] == "fresh"
    _, contacts = call(server, analyst, "get_contact_history", invoice_id="INV-1053")
    assert [c["kind"] for c in contacts["contacts"]] == ["reminder", "reminder"]


@pytest.mark.parametrize("bearer", ["", "not-a-token"])
def test_requests_without_a_valid_token_get_401(server: str, bearer: str) -> None:
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    response = http.post(server, json={}, headers=headers, trust_env=False)
    assert response.status_code == 401


def test_expired_and_revoked_tokens_get_401(db: sa.Engine, server: str) -> None:
    expired = token(db, lifetime=timedelta(seconds=-1))
    revoked = token(db)
    access.revoke(db, access.verify(db, revoked, NOW).token_id, NOW)  # type: ignore[union-attr]
    for bearer in (expired, revoked):
        headers = {"Authorization": f"Bearer {bearer}"}
        assert http.post(server, json={}, headers=headers).status_code == 401


def test_viewer_is_denied_contact_history(db: sa.Engine, server: str) -> None:
    viewer = token(db, "viewer")
    refused, message = call(
        server, viewer, "get_contact_history", invoice_id="INV-1052"
    )
    assert refused
    assert "Access denied: viewer cannot use get_contact_history" in message
    assert not call(server, viewer, "get_invoice", invoice_id="INV-1052")[0]


def test_token_for_one_customer_cannot_read_another(db: sa.Engine, server: str) -> None:
    scoped = token(db, customers=["CUS-2"])
    assert not call(server, scoped, "get_invoice", invoice_id="INV-1051")[0]
    for tool, argument in [
        ("get_invoice", {"invoice_id": "INV-1052"}),
        ("get_payment_history", {"invoice_id": "INV-1052"}),
        ("get_contact_history", {"invoice_id": "INV-1052"}),
        ("get_customer", {"customer_id": "CUS-3"}),
    ]:
        refused, message = call(server, scoped, tool, **argument)
        assert refused, tool
        assert "Access denied" in message
        assert "Cobalto" not in message


def test_scoped_token_cannot_probe_which_invoices_exist(
    db: sa.Engine, server: str
) -> None:
    scoped = token(db, customers=["CUS-2"])
    _, hidden = call(server, scoped, "get_invoice", invoice_id="INV-1052")
    _, missing = call(server, scoped, "get_invoice", invoice_id="INV-9999")
    assert hidden.replace("INV-1052", "X") == missing.replace("INV-9999", "X")
    _, unscoped = call(server, token(db), "get_invoice", invoice_id="INV-9999")
    assert "No invoice INV-9999" in unscoped


def test_scoped_token_cannot_probe_which_customers_exist(
    db: sa.Engine, server: str
) -> None:
    """A customer without invoices has no invoice check to fall back on."""
    with db.begin() as conn:
        conn.execute(
            sa.insert(ledger.customers).values(customer_id="CUS-9", name="Hidden Demo")
        )
    scoped = token(db, customers=["CUS-2"])
    refused, hidden = call(server, scoped, "get_customer", customer_id="CUS-9")
    assert refused
    _, missing = call(server, scoped, "get_customer", customer_id="CUS-404")
    assert hidden.replace("CUS-9", "X") == missing.replace("CUS-404", "X")


@pytest.mark.parametrize("invoice_id", ["1052", "INV-1' OR '1'='1", "INV-1052\n", ""])
def test_malformed_ids_are_rejected(
    db: sa.Engine, server: str, invoice_id: str
) -> None:
    refused, message = call(server, token(db), "get_invoice", invoice_id=invoice_id)
    assert refused
    assert "invoice_id" in message


def test_failed_events_are_hidden_from_viewers(db: sa.Engine, server: str) -> None:
    with db.begin() as conn:
        conn.execute(
            sa.insert(ledger.inbox_events).values(
                event_id="EVT-990",
                event_type="payment.received.v1",
                payment_id="PAY-780",
                payload={"invoice_id": "INV-1052"},
                status="dead",
                detail="Gave up after 5 attempts: ERP returned HTTP 503",
            )
        )
    _, health = call(server, token(db, "viewer"), "get_sync_health")
    assert (health["dead"], health["failed_events"]) == (1, None)
    _, health = call(server, token(db), "get_sync_health")
    assert [e["event_id"] for e in health["failed_events"]] == ["EVT-990"]
    _, health = call(server, token(db, customers=["CUS-2"]), "get_sync_health")
    assert health["failed_events"] == []


def test_tools_declare_what_they_change_and_none_approves(
    db: sa.Engine, server: str
) -> None:
    async def use(client: Client) -> dict[str, bool | None]:
        tools = (await client.list_tools()).tools
        return {
            t.name: t.annotations.read_only_hint if t.annotations else None
            for t in tools
        }

    assert connected(server, token(db), use) == {
        "get_customer": True,
        "get_invoice": True,
        "get_payment_history": True,
        "get_contact_history": True,
        "get_sync_health": True,
        "get_request": True,
        "propose_ticket": False,
        "propose_event_replay": False,
        "create_ticket": False,
        "replay_event": False,
    }


def test_agent_creates_a_ticket_only_after_a_person_approves(
    db: sa.Engine, server: str
) -> None:
    agent = token(db)
    wanted = {"invoice_id": "INV-1052", "summary": "Compare PAY-780 with the ledger."}
    _, request = call(server, agent, "propose_ticket", **wanted)
    request_id = request["request_id"]
    refused, message = call(
        server, agent, "create_ticket", request_id=request_id, **wanted
    )
    assert refused
    assert "not approved yet" in message

    secret = access.issue(
        db,
        name="ana",
        role="analyst",
        kind="person",
        customers=None,
        now=NOW,
        lifetime=timedelta(hours=1),
    )
    ana = access.verify(db, secret, NOW)
    assert ana is not None
    ActionService(db, ana, lambda: NOW).decide(request_id, approve=True)
    _, shown = call(server, agent, "get_request", request_id=request_id)
    assert (shown["status"], shown["decided_by"]) == ("approved", "ana")
    refused, created = call(
        server, agent, "create_ticket", request_id=request_id, **wanted
    )
    assert not refused
    assert (created["ticket_id"], created["approved_by"]) == ("TKT-1", "ana")
    refused, message = call(
        server, agent, "create_ticket", request_id=request_id, **wanted
    )
    assert refused
    assert "already used: TKT-1" in message


def test_unexpected_failure_does_not_leak_details(db: sa.Engine, server: str) -> None:
    analyst = token(db)
    with db.begin() as conn:
        conn.execute(sa.text("ALTER TABLE customer_contacts RENAME TO hidden_contacts"))
    refused, message = call(server, analyst, "get_invoice", invoice_id="INV-1052")
    assert refused
    assert "customer_contacts" not in message


def test_only_a_hash_of_the_token_is_stored(db: sa.Engine) -> None:
    secret = token(db)
    with db.connect() as conn:
        stored = str(conn.execute(sa.select(access.access_tokens)).all())
    assert secret not in stored
    assert len(secret) >= 40


def test_cli_issues_a_working_token_and_revokes_it(
    db: sa.Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(ledger, "database", lambda: db)
    assert (
        access.main(["issue", "--name", "ana", "--role", "viewer", "--kind", "person"])
        == 0
    )
    secret = capsys.readouterr().out.strip()
    principal = access.verify(db, secret, datetime.now(UTC))
    assert principal is not None
    assert (principal.name, principal.role, principal.customers) == (
        "ana",
        "viewer",
        None,
    )
    assert access.main(["revoke", str(principal.token_id)]) == 0
    assert access.verify(db, secret, datetime.now(UTC)) is None
    assert access.main(["revoke", str(principal.token_id)]) == 1


def test_token_can_be_issued_only_for_a_known_customer(db: sa.Engine) -> None:
    with pytest.raises(ValueError, match="CUS-404"):
        token(db, customers=["CUS-404"])
