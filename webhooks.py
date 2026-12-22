"""Receive signed ERP payment notifications into a durable PostgreSQL inbox.

Run with: uv run --locked uvicorn webhooks:app_from_env --factory --port 8766
"""

import hashlib
import hmac
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import sqlalchemy as sa
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

import ledger

PATH = "/webhooks/erp/payments"
MAX_BODY_BYTES = 16 * 1024
TOLERANCE_SECONDS = 300
MIN_SECRET_LENGTH = 32
Outcome = Literal["accepted", "duplicate"]


class PaymentReceived(BaseModel, strict=True, frozen=True, extra="forbid"):
    event_type: Literal["payment.received.v1"]
    event_id: str = Field(pattern=r"^EVT-[0-9]+$")
    payment_id: str = Field(pattern=r"^PAY-[0-9]+$")
    invoice_id: str = Field(pattern=r"^INV-[0-9]+$")
    currency: Literal["BRL"]
    amount_minor: int = Field(gt=0, le=2**63 - 1)


class EventConflict(Exception):
    """An event ID was delivered again with different content."""


def sign(secret: bytes, timestamp: int, body: bytes) -> str:
    """HMAC-SHA256 over the timestamp and the exact bytes received."""
    message = str(timestamp).encode() + b"." + body
    return "v1=" + hmac.new(secret, message, hashlib.sha256).hexdigest()


def signature_headers(secret: bytes, timestamp: int, body: bytes) -> dict[str, str]:
    return {
        "X-FinOps-Timestamp": str(timestamp),
        "X-FinOps-Signature": sign(secret, timestamp, body),
    }


def verify(
    secret: bytes, timestamp: str | None, signature: str | None, body: bytes, now: float
) -> bool:
    if not timestamp or not signature or not re.fullmatch(r"[0-9]{1,12}", timestamp):
        return False
    if abs(now - int(timestamp)) > TOLERANCE_SECONDS:
        return False
    expected = sign(secret, int(timestamp), body).encode()
    return hmac.compare_digest(expected, signature.encode("latin-1"))


def load_secret() -> bytes:
    load_dotenv(Path(__file__).with_name(".env"))
    secret = os.getenv("FINOPS_WEBHOOK_SECRET", "")
    if len(secret) < MIN_SECRET_LENGTH:
        raise RuntimeError(
            "Set FINOPS_WEBHOOK_SECRET to 32+ characters: uv run python -m init_env"
        )
    return secret.encode()


def inbox_store(engine: sa.Engine) -> Callable[[PaymentReceived], Outcome]:
    """Persist an event once, keyed by event_id. Commit before returning."""
    events = ledger.inbox_events

    def store(event: PaymentReceived) -> Outcome:
        payload = event.model_dump()
        with engine.begin() as conn:
            added = conn.scalar(
                insert(events)
                .values(
                    event_id=event.event_id,
                    event_type=event.event_type,
                    payment_id=event.payment_id,
                    payload=payload,
                )
                .on_conflict_do_nothing()
                .returning(events.c.event_id)
            )
            if added is not None:
                return "accepted"
            stored = conn.scalar(
                sa.select(events.c.payload).where(events.c.event_id == event.event_id)
            )
        if stored != payload:
            raise EventConflict(event.event_id)
        return "duplicate"

    return store


def _error(status: int, detail: str, **headers: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


def create_app(
    *,
    secret: bytes,
    store: Callable[[PaymentReceived], Outcome],
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    app = FastAPI(title="FinOps | ERP webhook receiver", docs_url=None, redoc_url=None)

    @app.post(PATH)
    async def receive(request: Request) -> JSONResponse:
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return _error(413, "Payload too large")
        raw = bytes(body)
        headers = request.headers
        if not verify(
            secret,
            headers.get("x-finops-timestamp"),
            headers.get("x-finops-signature"),
            raw,
            clock(),
        ):
            return _error(401, "Invalid signature")
        try:
            event = PaymentReceived.model_validate_json(raw)
        except ValidationError:
            return _error(422, "Invalid payment event")
        try:
            outcome = await run_in_threadpool(store, event)
        except EventConflict:
            return _error(409, "Event ID reused with different content")
        except SQLAlchemyError:
            return _error(503, "Inbox unavailable, retry later", **{"Retry-After": "5"})
        status = 202 if outcome == "accepted" else 200
        return JSONResponse(
            {"status": outcome, "event_id": event.event_id}, status_code=status
        )

    return app


def app_from_env() -> FastAPI:
    return create_app(secret=load_secret(), store=inbox_store(ledger.database()))
