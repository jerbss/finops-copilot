import time

import pytest
from fastapi.testclient import TestClient

import erp
from erp import app

client = TestClient(app)


def test_lookup_returns_payment_in_centavos() -> None:
    response = client.get("/payments/PAY-731")
    assert response.status_code == 200
    assert response.json() == {
        "payment_id": "PAY-731",
        "invoice_id": "INV-1042",
        "amount_minor": 12500,
        "currency": "BRL",
    }


def test_unknown_payment_is_not_reported_as_paid() -> None:
    response = client.get("/payments/PAY-999")
    assert response.status_code == 404
    assert response.json() == {"detail": "Payment not found"}


def test_malformed_identifier_is_rejected() -> None:
    assert client.get("/payments/731").status_code == 422


def test_simulated_outage_fails_only_the_requested_lookups() -> None:
    assert client.post("/simulate/outage", json={"remaining": 2}).status_code == 204
    codes = [client.get("/payments/PAY-731").status_code for _ in range(3)]
    assert codes == [503, 503, 200]


def test_simulated_timeout_delays_the_response(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(erp, "TIMEOUT_DELAY_SECONDS", 0.05)
    client.post("/simulate/outage", json={"remaining": 1, "mode": "timeout"})
    started = time.monotonic()
    assert client.get("/payments/PAY-731").status_code == 200
    assert time.monotonic() - started >= 0.05


@pytest.mark.parametrize(
    "body", [{"remaining": -1}, {"remaining": 101}, {"mode": "crash"}]
)
def test_outage_request_is_validated(body: dict[str, object]) -> None:
    assert client.post("/simulate/outage", json=body).status_code == 422
