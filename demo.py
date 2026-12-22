"""Run the v0.1.0 scenario end to end in a throwaway PostgreSQL schema.

Starts the ERP simulator and the webhook receiver in-process on free local
ports, then walks through duplicate delivery, an ERP outage and missed webhooks
recovered by reconciliation. Prints what it observes and drops the schema.

Requires PostgreSQL from compose.yaml and the local .env (python -m init_env).
Usage: uv run --locked python -m demo
"""

import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2 as http
import sqlalchemy as sa
import uvicorn
from alembic import command
from alembic.config import Config
from fastapi import FastAPI

import erp
import ledger
import reconcile
import send_webhook
import webhooks
import worker
from erp_client import Payment, PaymentPage, fetch_payment, list_payments

ROOT = Path(__file__).resolve().parent
FAST_RETRY = worker.RetryPolicy(max_attempts=5, base_seconds=0.2, cap_seconds=1.0)


@contextmanager
def serve(app: FastAPI) -> Iterator[str]:
    """Run an ASGI app on a free loopback port for the duration of the block."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("Demo server did not start")
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@contextmanager
def scratch_schema() -> Iterator[sa.Engine]:
    """A migrated, seeded schema that is dropped afterwards."""
    schema = f"demo_{uuid4().hex[:12]}"
    admin = ledger.database()
    with admin.begin() as conn:
        conn.execute(sa.schema.CreateSchema(schema))
    engine = sa.create_engine(
        admin.url,
        connect_args={"options": f"-csearch_path={schema}", "connect_timeout": 5},
    )
    try:
        with engine.begin() as conn:
            config = Config(str(ROOT / "alembic.ini"))
            config.attributes["connection"] = conn
            command.upgrade(config, "head")
            ledger.seed_demo(conn)
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(sa.schema.DropSchema(schema, cascade=True))
        admin.dispose()


def _event(event_id: str, payment: Payment) -> bytes:
    payload = {"event_type": "payment.received.v1", "event_id": event_id}
    return json.dumps(payload | payment.model_dump()).encode()


def run(quiet: bool = False) -> dict[str, Any]:
    say: Callable[..., None] = (lambda *_: None) if quiet else print
    report: dict[str, Any] = {}
    secret = webhooks.load_secret()
    with scratch_schema() as engine:
        receiver = webhooks.create_app(
            secret=secret, store=webhooks.inbox_store(engine)
        )
        with (
            serve(erp.app) as erp_url,
            serve(receiver) as hook_url,
            http.Client(base_url=erp_url, trust_env=False) as erp_api,
            http.Client(base_url=hook_url, trust_env=False, timeout=5) as hooks,
        ):
            erp_api.post("/simulate/outage", json={"remaining": 0})

            def fetch(payment_id: str) -> Payment:
                return fetch_payment(erp_api, payment_id)

            def deliver(body: bytes) -> int:
                sent = send_webhook.deliver(hooks, body, secret, int(time.time()))
                say(
                    f"   {json.loads(body)['event_id']}: HTTP {sent.status_code} {sent.json()['status']}"
                )
                return sent.status_code

            say("1. Duplicate delivery of one payment (PAY-731)")
            first = (ROOT / "examples/payment-received.json").read_bytes()
            second = (ROOT / "examples/payment-renotified.json").read_bytes()
            report["deliveries"] = [deliver(b) for b in (first, first, second)]
            for r in worker.drain(engine, fetch):
                say(f"   worker {r.event_id}: {r.status} / {r.outcome}")

            say("2. ERP fails the next two lookups (PAY-750)")
            erp_api.post("/simulate/outage", json={"remaining": 2})
            delivered = erp.PAYMENTS["PAY-750"].model_dump()
            deliver(_event("EVT-950", Payment.model_validate(delivered)))
            final = None
            for _ in range(40):
                for r in worker.drain(engine, fetch, policy=FAST_RETRY):
                    say(
                        f"   attempt {r.attempts}: {r.status} {r.outcome or r.detail or ''}"
                    )
                    final = r
                if final is not None and final.status != "deferred":
                    break
                time.sleep(0.1)
            report["outage_attempts"] = final.attempts if final else None

            say(
                "3. Webhooks never sent for PAY-740 and PAY-741: reconcile, page size 2"
            )

            def list_page(after: str | None) -> PaymentPage:
                return list_payments(erp_api, after, 2)

            summary = reconcile.run(engine, list_page)
            for f in summary.findings:
                say(
                    f"   {f.payment_id}: {f.result}{': ' + f.detail if f.detail else ''}"
                )
            counts = ("scanned", "inserted", "duplicate", "conflict", "rejected")
            report["reconciliation"] = {k: getattr(summary, k) for k in counts}
            say(
                "   summary: " + ", ".join(f"{k} {getattr(summary, k)}" for k in counts)
            )

        paid = sa.func.coalesce(sa.func.sum(ledger.payments.c.amount_minor), 0)
        balances = (
            sa.select(
                ledger.invoices.c.invoice_id, ledger.invoices.c.total_minor - paid
            )
            .outerjoin(ledger.payments)
            .group_by(ledger.invoices.c.invoice_id)
            .order_by(ledger.invoices.c.invoice_id)
        )
        with engine.connect() as conn:
            report["balances"] = {i: int(b) for i, b in conn.execute(balances)}
            report["payments"] = conn.scalar(
                sa.select(sa.func.count()).select_from(ledger.payments)
            )
    say(
        f"Ledger: {report['payments']} payments; outstanding centavos {report['balances']}"
    )
    return report


if __name__ == "__main__":
    run()
