import httpx2 as http
import pytest

import erp_client as client

PAYMENT = {
    "payment_id": "PAY-731",
    "invoice_id": "INV-1042",
    "amount_minor": 12500,
    "currency": "BRL",
}


def test_lookup_uses_erp_endpoint_and_returns_typed_payment() -> None:
    def handle(request: http.Request) -> http.Response:
        assert request.method == "GET"
        assert str(request.url) == "http://erp.test/payments/PAY-731"
        return http.Response(200, json=PAYMENT)

    with http.Client(
        base_url="http://erp.test", transport=http.MockTransport(handle)
    ) as api:
        assert client.fetch_payment(api, "PAY-731").model_dump() == PAYMENT


@pytest.mark.parametrize("payment_id", ["731", "PAY-1/../other", "PAY-1\n"])
def test_invalid_id_never_reaches_erp(payment_id: str) -> None:
    def unexpected(request: http.Request) -> http.Response:
        pytest.fail("Invalid ID reached the ERP")

    with (
        http.Client(
            base_url="http://erp.test", transport=http.MockTransport(unexpected)
        ) as api,
        pytest.raises(ValueError, match="Invalid payment ID"),
    ):
        client.fetch_payment(api, payment_id)


@pytest.mark.parametrize(
    ("status", "message"),
    [(404, "Payment not found"), (503, "HTTP 503"), (302, "HTTP 302")],
)
def test_http_errors_are_distinct(status: int, message: str) -> None:
    transport = http.MockTransport(lambda _: http.Response(status, json=PAYMENT))
    with (
        http.Client(base_url="http://erp.test", transport=transport) as api,
        pytest.raises(client.ERPError, match=message),
    ):
        client.fetch_payment(api, "PAY-731")


@pytest.mark.parametrize(
    "payload",
    [
        b"not JSON",
        {**PAYMENT, "payment_id": "PAY-999"},
        {**PAYMENT, "amount_minor": 0},
        {**PAYMENT, "amount_minor": "12500"},
        {**PAYMENT, "invoice_id": ""},
        {**PAYMENT, "currency": "USD"},
    ],
)
def test_untrustworthy_records_are_rejected(payload: object) -> None:
    def handle(request: http.Request) -> http.Response:
        if isinstance(payload, bytes):
            return http.Response(200, content=payload)
        return http.Response(200, json=payload)

    with (
        http.Client(
            base_url="http://erp.test", transport=http.MockTransport(handle)
        ) as api,
        pytest.raises(client.ERPError, match="Invalid ERP response"),
    ):
        client.fetch_payment(api, "PAY-731")


@pytest.mark.parametrize(
    ("error", "message"),
    [(http.ReadTimeout, "timed out"), (http.ConnectError, "unavailable")],
)
def test_transport_failure_is_not_a_missing_payment(
    error: type[http.RequestError], message: str
) -> None:
    def handle(request: http.Request) -> http.Response:
        raise error("simulated failure", request=request)

    with (
        http.Client(
            base_url="http://erp.test", transport=http.MockTransport(handle)
        ) as api,
        pytest.raises(client.ERPError, match=message),
    ):
        client.fetch_payment(api, "PAY-731")


def test_cli_reports_invalid_input(capsys: pytest.CaptureFixture[str]) -> None:
    assert client.main(["731"]) == 2
    assert "Invalid payment ID" in capsys.readouterr().err
