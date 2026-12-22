"""Webhook authentication, validation and durable inbox behavior."""

import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

import ledger
import send_webhook
import webhooks

ROOT = Path(__file__).resolve().parents[1]
FIRST = (ROOT / "examples/payment-received.json").read_bytes()
RENOTIFIED = (ROOT / "examples/payment-renotified.json").read_bytes()
SECRET = b"test-only-secret-with-at-least-32-chars"
NOW = 1_800_000_000
requires_db = pytest.mark.skipif(
    os.getenv("FINOPS_TEST_DB") != "1",
    reason="Set FINOPS_TEST_DB=1 for PostgreSQL tests",
)
Store = Callable[[webhooks.PaymentReceived], webhooks.Outcome]


def signed(body: bytes, timestamp: int = NOW, secret: bytes = SECRET) -> dict[str, str]:
    return webhooks.signature_headers(secret, timestamp, body)


def receiver(store: Store) -> TestClient:
    app = webhooks.create_app(secret=SECRET, store=store, clock=lambda: NOW)
    return TestClient(app)


class Recorder:
    def __init__(self) -> None:
        self.events: list[webhooks.PaymentReceived] = []

    def __call__(self, event: webhooks.PaymentReceived) -> webhooks.Outcome:
        self.events.append(event)
        return "accepted"


def stored_ids(db: sa.Engine) -> list[str]:
    with db.connect() as conn:
        query = sa.select(ledger.inbox_events.c.event_id).order_by("event_id")
        return list(conn.scalars(query))


def test_signed_event_is_stored_before_acknowledgement() -> None:
    store = Recorder()
    response = receiver(store).post(webhooks.PATH, content=FIRST, headers=signed(FIRST))
    assert response.status_code == 202
    assert response.json() == {"status": "accepted", "event_id": "EVT-901"}
    assert [event.payment_id for event in store.events] == ["PAY-731"]


@pytest.mark.parametrize(
    "offset", [-webhooks.TOLERANCE_SECONDS, webhooks.TOLERANCE_SECONDS]
)
def test_clock_skew_inside_tolerance_is_accepted(offset: int) -> None:
    headers = signed(FIRST, NOW + offset)
    assert (
        receiver(Recorder())
        .post(webhooks.PATH, content=FIRST, headers=headers)
        .status_code
        == 202
    )


@pytest.mark.parametrize(
    "headers",
    [
        {},
        signed(FIRST, secret=b"another-secret-with-at-least-32-chars"),
        signed(FIRST, NOW - webhooks.TOLERANCE_SECONDS - 1),
        signed(FIRST, NOW + webhooks.TOLERANCE_SECONDS + 1),
        signed(FIRST + b" "),
        {**signed(FIRST), "X-FinOps-Timestamp": "1.8e9"},
        {**signed(FIRST), "X-FinOps-Signature": "sha256=" + "0" * 64},
    ],
    ids=[
        "missing",
        "wrong-secret",
        "stale",
        "future",
        "altered-body",
        "bad-timestamp",
        "wrong-scheme",
    ],
)
def test_unauthenticated_requests_never_reach_the_inbox(
    headers: dict[str, str],
) -> None:
    store = Recorder()
    response = receiver(store).post(webhooks.PATH, content=FIRST, headers=headers)
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid signature"}
    assert store.events == []


@pytest.mark.parametrize(
    "body",
    [
        b"not JSON",
        b"{}",
        FIRST.replace(b"12500", b"0"),
        FIRST.replace(b"12500", b"125.5"),
        FIRST.replace(b"12500", b'"12500"'),
        FIRST.replace(b"BRL", b"USD"),
        FIRST.replace(b'"EVT-901"', b'"EVT-901", "note": "extra"'),
    ],
    ids=[
        "not-json",
        "empty",
        "zero",
        "fraction",
        "string-amount",
        "currency",
        "extra-field",
    ],
)
def test_malformed_events_are_rejected_before_storage(body: bytes) -> None:
    store = Recorder()
    response = receiver(store).post(webhooks.PATH, content=body, headers=signed(body))
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid payment event"}
    assert store.events == []


def test_oversized_body_is_rejected_before_authentication() -> None:
    body = b" " * (webhooks.MAX_BODY_BYTES + 1)
    store = Recorder()
    response = receiver(store).post(webhooks.PATH, content=body, headers=signed(body))
    assert response.status_code == 413
    assert store.events == []


def test_storage_failure_is_retryable() -> None:
    def unavailable(event: webhooks.PaymentReceived) -> webhooks.Outcome:
        raise OperationalError("INSERT", {}, ConnectionError("database down"))

    response = receiver(unavailable).post(
        webhooks.PATH, content=FIRST, headers=signed(FIRST)
    )
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert "database down" not in response.text


def test_sender_signature_is_accepted_by_receiver() -> None:
    store = Recorder()
    with receiver(store) as api:
        assert send_webhook.deliver(api, FIRST, SECRET, NOW).status_code == 202
    assert [event.event_id for event in store.events] == ["EVT-901"]


def test_receiver_refuses_a_short_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINOPS_WEBHOOK_SECRET", "too-short")
    with pytest.raises(RuntimeError, match="FINOPS_WEBHOOK_SECRET"):
        webhooks.load_secret()


@requires_db
def test_retry_after_a_lost_acknowledgement_is_a_duplicate(db: sa.Engine) -> None:
    api = receiver(webhooks.inbox_store(db))
    first = api.post(webhooks.PATH, content=FIRST, headers=signed(FIRST))
    retry = api.post(webhooks.PATH, content=FIRST, headers=signed(FIRST, NOW + 30))
    assert (first.status_code, retry.status_code) == (202, 200)
    assert retry.json() == {"status": "duplicate", "event_id": "EVT-901"}
    assert stored_ids(db) == ["EVT-901"]


@requires_db
def test_two_notifications_for_one_payment_are_both_received(db: sa.Engine) -> None:
    api = receiver(webhooks.inbox_store(db))
    for body in (FIRST, RENOTIFIED):
        assert (
            api.post(webhooks.PATH, content=body, headers=signed(body)).status_code
            == 202
        )
    assert stored_ids(db) == ["EVT-901", "EVT-902"]
    with db.connect() as conn:
        payment_ids = set(conn.scalars(sa.select(ledger.inbox_events.c.payment_id)))
        applied = conn.scalar(sa.select(sa.func.count()).select_from(ledger.payments))
    assert payment_ids == {"PAY-731"}
    assert applied == 0


@requires_db
@pytest.mark.parametrize(
    ("bodies", "outcomes", "expected_ids"),
    [
        ((FIRST, FIRST), ["accepted", "duplicate"], ["EVT-901"]),
        ((FIRST, RENOTIFIED), ["accepted", "accepted"], ["EVT-901", "EVT-902"]),
    ],
    ids=["same-event", "same-payment"],
)
def test_concurrent_delivery(
    db: sa.Engine,
    bodies: tuple[bytes, bytes],
    outcomes: list[str],
    expected_ids: list[str],
) -> None:
    store = webhooks.inbox_store(db)
    start = Barrier(2, timeout=10)

    def deliver(body: bytes) -> webhooks.Outcome:
        event = webhooks.PaymentReceived.model_validate_json(body)
        start.wait()
        return store(event)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(deliver, bodies))
    assert sorted(results) == outcomes
    assert stored_ids(db) == expected_ids


@requires_db
def test_reused_event_id_with_changed_content_is_a_conflict(db: sa.Engine) -> None:
    api = receiver(webhooks.inbox_store(db))
    changed = FIRST.replace(b"INV-1042", b"INV-1043")
    assert (
        api.post(webhooks.PATH, content=FIRST, headers=signed(FIRST)).status_code == 202
    )
    response = api.post(webhooks.PATH, content=changed, headers=signed(changed))
    assert response.status_code == 409
    with db.connect() as conn:
        payload = conn.scalar(sa.select(ledger.inbox_events.c.payload))
    assert payload["invoice_id"] == "INV-1042"
