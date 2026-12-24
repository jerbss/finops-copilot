"""Expose authorized invoice evidence and supervised actions over MCP.

Run with: uv run --locked uvicorn mcp_server:app_from_env --factory --port 8770
Connect to http://127.0.0.1:8770/mcp with an "Authorization: Bearer <token>" header.
Create a token with:
  python -m access issue --name assistant --role analyst --kind agent

No tool approves anything. A person does that outside MCP: python -m approvals
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated

import sqlalchemy as sa
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl, Field
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool

import access
import ledger
from approvals import (
    ActionRequest,
    ActionService,
    ApprovalError,
    EventReplayed,
    TicketCreated,
)
from case_service import (
    CaseService,
    ContactHistory,
    CustomerView,
    PaymentHistory,
    SyncHealth,
)
from invoice_case import InvoiceFacts

RESOURCE = "http://127.0.0.1:8770/mcp"
Clock = Callable[[], datetime]
InvoiceId = Annotated[
    str, Field(pattern=r"^INV-[0-9]{1,12}$", description="Example: INV-1052")
]
CustomerId = Annotated[
    str, Field(pattern=r"^CUS-[0-9]{1,12}$", description="Example: CUS-3")
]
EventId = Annotated[
    str, Field(pattern=r"^EVT-[0-9]{1,12}$", description="Example: EVT-901")
]
RequestId = Annotated[
    str, Field(pattern=r"^REQ-[0-9a-f]{16}$", description="From a propose tool")
]
Summary = Annotated[str, Field(min_length=10, max_length=500)]
Reason = Annotated[str, Field(min_length=3, max_length=500)]
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
PROPOSAL = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, open_world_hint=False
)
WRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)


class TokenVerifier:
    """Checks the bearer token on every request, so revoking takes effect at once."""

    def __init__(self, engine: sa.Engine, clock: Clock) -> None:
        self._engine = engine
        self._clock = clock

    async def verify_token(self, token: str) -> AccessToken | None:
        principal = await run_in_threadpool(
            access.verify, self._engine, token, self._clock()
        )
        if principal is None:
            return None
        return AccessToken(
            token=token,
            client_id=principal.name,
            subject=str(principal.token_id),
            scopes=[principal.role],
            resource=RESOURCE,
        )


def _answer[T](lookup: Callable[[], T]) -> T:
    """Expected refusals reach the caller. Anything else stays on the server."""
    try:
        return lookup()
    except (access.AccessDenied, ApprovalError, LookupError, ValueError) as exc:
        raise ToolError(str(exc)) from exc


def create_app(
    engine: sa.Engine, clock: Clock = lambda: datetime.now(UTC)
) -> Starlette:
    server = MCPServer(
        "finops-copilot",
        instructions=(
            "Fictional receivables data. A null confirmed_outstanding_minor means the"
            " balance is unknown, not zero and not a debt. Amounts are centavos."
            " Actions need two steps: propose, wait for a person to approve outside"
            " MCP, then execute with the request ID and identical arguments."
        ),
        token_verifier=TokenVerifier(engine, clock),
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(RESOURCE),
            resource_server_url=AnyHttpUrl(RESOURCE),
            validate_token_resource=True,
        ),
        log_level="WARNING",
    )

    def caller() -> access.Principal:
        token = get_access_token()
        principal = access.verify(engine, token.token, clock()) if token else None
        if principal is None:
            raise access.AccessDenied("Access denied: sign in again")
        return principal

    def service() -> CaseService:
        return CaseService(engine, caller(), clock)

    def actions() -> ActionService:
        return ActionService(engine, caller(), clock)

    @server.tool(annotations=READ_ONLY)
    def get_customer(customer_id: CustomerId) -> CustomerView:
        """A customer and the status of each of their invoices."""
        return _answer(lambda: service().get_customer(customer_id))

    @server.tool(annotations=READ_ONLY)
    def get_invoice(invoice_id: InvoiceId) -> InvoiceFacts:
        """Status, balance, payments and open dispute of one invoice.

        Status "unconfirmed" means payment evidence is missing or outdated. Do not
        treat it as a debt; read "reasons".
        """
        return _answer(lambda: service().get_invoice(invoice_id))

    @server.tool(annotations=READ_ONLY)
    def get_payment_history(invoice_id: InvoiceId) -> PaymentHistory:
        """Recorded payments, notifications still waiting and data freshness."""
        return _answer(lambda: service().get_payment_history(invoice_id))

    @server.tool(annotations=READ_ONLY)
    def get_contact_history(invoice_id: InvoiceId) -> ContactHistory:
        """Reminders and formal notices already sent. Analysts and admins only."""
        return _answer(lambda: service().get_contact_history(invoice_id))

    @server.tool(annotations=READ_ONLY)
    def get_sync_health() -> SyncHealth:
        """When the ledger last matched the ERP, and notifications that failed."""
        return _answer(lambda: service().get_sync_health())

    @server.tool(annotations=PROPOSAL)
    def propose_ticket(invoice_id: InvoiceId, summary: Summary) -> ActionRequest:
        """Ask a person to approve an investigation ticket. Creates no ticket."""
        return _answer(lambda: actions().propose_ticket(invoice_id, summary))

    @server.tool(annotations=PROPOSAL)
    def propose_event_replay(event_id: EventId, reason: Reason) -> ActionRequest:
        """Ask an admin to approve retrying a failed notification. Admins only."""
        return _answer(lambda: actions().propose_replay(event_id, reason))

    @server.tool(annotations=READ_ONLY)
    def get_request(request_id: RequestId) -> ActionRequest:
        """Whether a person approved or denied a request, and until when."""
        return _answer(lambda: actions().get(request_id))

    @server.tool(annotations=WRITE)
    def create_ticket(
        request_id: RequestId, invoice_id: InvoiceId, summary: Summary
    ) -> TicketCreated:
        """Create the ticket a person approved. Works once, with the same text."""
        return _answer(lambda: actions().create_ticket(request_id, invoice_id, summary))

    @server.tool(annotations=WRITE)
    def replay_event(
        request_id: RequestId, event_id: EventId, reason: Reason
    ) -> EventReplayed:
        """Retry the notification an admin approved. Works once."""
        return _answer(lambda: actions().replay_event(request_id, event_id, reason))

    return server.streamable_http_app(stateless_http=True, json_response=True)


def app_from_env() -> Starlette:
    return create_app(ledger.database())
