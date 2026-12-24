"""Authorized reads. MCP tools and the analyst workspace both go through here.

Every method checks the caller's role and customer scope before returning data,
so no entry point can skip the rules by talking to the database itself.
"""

from collections.abc import Callable
from dataclasses import dataclass, fields
from datetime import datetime
from typing import Literal

import sqlalchemy as sa

import ledger
from access import AccessDenied, Principal
from invoice_case import (
    Contact,
    InvoiceCase,
    InvoiceFacts,
    InvoiceNotFound,
    Notification,
    PaymentView,
    Status,
    SyncState,
    get_case,
    sync_state,
)


class CustomerNotFound(LookupError):
    """FinOps has no customer with this ID."""


@dataclass(frozen=True)
class InvoiceLine:
    invoice_id: str
    status: Status
    recorded_outstanding_minor: int
    confirmed_outstanding_minor: int | None
    days_overdue: int | None


@dataclass(frozen=True)
class CustomerView:
    customer_id: str
    name: str
    invoices: tuple[InvoiceLine, ...]


@dataclass(frozen=True)
class PaymentHistory:
    invoice_id: str
    sync: SyncState
    payments: tuple[PaymentView, ...]
    unapplied_notifications: tuple[Notification, ...]


@dataclass(frozen=True)
class ContactHistory:
    invoice_id: str
    contacts: tuple[Contact, ...]


@dataclass(frozen=True)
class FailedEvent:
    event_id: str
    payment_id: str
    status: Literal["needs_review", "dead"]
    attempts: int
    detail: str | None
    received_at: datetime


@dataclass(frozen=True)
class SyncHealth:
    sync: SyncState
    pending: int
    needs_review: int
    dead: int
    failed_events: tuple[FailedEvent, ...] | None
    """Null means the caller may not see them, not that there are none."""


class CaseService:
    def __init__(
        self, engine: sa.Engine, principal: Principal, clock: Callable[[], datetime]
    ) -> None:
        self._engine = engine
        self._principal = principal
        self._clock = clock

    def _out_of_scope(self, resource_id: str) -> AccessDenied:
        # The same answer for hidden and missing records: a limited token must not
        # learn which IDs exist.
        return AccessDenied(f"Access denied: this token does not cover {resource_id}")

    def _case(self, invoice_id: str) -> InvoiceCase:
        try:
            case = get_case(self._engine, invoice_id, self._clock())
        except InvoiceNotFound:
            if self._principal.customers is None:
                raise
            raise self._out_of_scope(invoice_id) from None
        if not self._principal.covers(case.customer_id):
            raise self._out_of_scope(invoice_id)
        return case

    def get_invoice(self, invoice_id: str) -> InvoiceFacts:
        self._principal.require("get_invoice")
        case = self._case(invoice_id)
        return InvoiceFacts(
            **{f.name: getattr(case, f.name) for f in fields(InvoiceFacts)}
        )

    def get_payment_history(self, invoice_id: str) -> PaymentHistory:
        self._principal.require("get_payment_history")
        case = self._case(invoice_id)
        return PaymentHistory(
            invoice_id, case.sync, case.payments, case.unapplied_notifications
        )

    def get_contact_history(self, invoice_id: str) -> ContactHistory:
        self._principal.require("get_contact_history")
        return ContactHistory(invoice_id, self._case(invoice_id).contacts)

    def get_customer(self, customer_id: str) -> CustomerView:
        self._principal.require("get_customer")
        if not self._principal.covers(customer_id):
            raise self._out_of_scope(customer_id)
        with self._engine.connect() as conn:
            name = conn.scalar(
                sa.select(ledger.customers.c.name).where(
                    ledger.customers.c.customer_id == customer_id
                )
            )
            invoice_ids = conn.scalars(
                sa.select(ledger.invoices.c.invoice_id)
                .where(ledger.invoices.c.customer_id == customer_id)
                .order_by(ledger.invoices.c.invoice_id)
            ).all()
        if name is None:
            raise CustomerNotFound(f"No customer {customer_id}")
        cases = [self._case(invoice_id) for invoice_id in invoice_ids]
        lines = tuple(
            InvoiceLine(**{f.name: getattr(case, f.name) for f in fields(InvoiceLine)})
            for case in cases
        )
        return CustomerView(customer_id, name, lines)

    def get_sync_health(self) -> SyncHealth:
        self._principal.require("get_sync_health")
        inbox, invoices = ledger.inbox_events.c, ledger.invoices.c
        visible: sa.ColumnElement[bool] = sa.true()
        if self._principal.customers is not None:
            visible = inbox.payload["invoice_id"].astext.in_(
                sa.select(invoices.invoice_id).where(
                    invoices.customer_id.in_(self._principal.customers)
                )
            )
        with self._engine.connect() as conn:
            sync = sync_state(conn, self._clock())
            counts = {
                row.status: row.total
                for row in conn.execute(
                    sa.select(inbox.status, sa.func.count().label("total"))
                    .where(visible)
                    .group_by(inbox.status)
                )
            }
            failed = [
                FailedEvent(*row)
                for row in conn.execute(
                    sa.select(
                        inbox.event_id,
                        inbox.payment_id,
                        inbox.status,
                        inbox.attempts,
                        sa.func.coalesce(inbox.detail, inbox.last_error),
                        inbox.received_at,
                    )
                    .where(visible, inbox.status.in_(["needs_review", "dead"]))
                    .order_by(inbox.received_at, inbox.event_id)
                )
            ]
        try:
            self._principal.require("see_failed_events")
            events: tuple[FailedEvent, ...] | None = tuple(failed)
        except AccessDenied:
            events = None
        return SyncHealth(
            sync,
            counts.get("pending", 0),
            counts.get("needs_review", 0),
            counts.get("dead", 0),
            events,
        )
