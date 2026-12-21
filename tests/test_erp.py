from fastapi.testclient import TestClient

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
