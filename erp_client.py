"""Read-only HTTP client for ERP payments."""

import argparse
import re
import sys
from typing import Literal

import httpx2 as http
from pydantic import BaseModel, Field, ValidationError


class ERPError(RuntimeError):
    """The ERP could not provide a trustworthy record."""


class PaymentNotFound(ERPError):
    """No payment is registered under this ID."""


class Payment(BaseModel, strict=True, frozen=True):
    payment_id: str
    invoice_id: str = Field(pattern="^INV-[0-9]+$")
    amount_minor: int = Field(gt=0)
    currency: Literal["BRL"]


def fetch_payment(api: http.Client, payment_id: str) -> Payment:
    if not re.fullmatch(r"PAY-[0-9]+", payment_id):
        raise ValueError("Invalid payment ID: expected PAY- followed by digits")
    try:
        response = api.get(
            f"/payments/{payment_id}", timeout=5.0, follow_redirects=False
        )
    except http.TimeoutException as exc:
        raise ERPError("ERP request timed out") from exc
    except http.RequestError as exc:
        raise ERPError("ERP unavailable") from exc
    if response.status_code == 404:
        raise PaymentNotFound("Payment not found")
    if response.status_code != 200:
        raise ERPError(f"ERP returned HTTP {response.status_code}")
    try:
        payment = Payment.model_validate_json(response.content)
    except ValidationError as exc:
        raise ERPError("Invalid ERP response: malformed payment") from exc
    if payment.payment_id != payment_id:
        raise ERPError("Invalid ERP response: payment ID mismatch")
    return payment


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Look up a payment in the local ERP simulator."
    )
    parser.add_argument("payment_id", help="Example: PAY-731")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535")
    try:
        with http.Client(
            base_url=f"http://127.0.0.1:{args.port}", trust_env=False
        ) as api:
            payment = fetch_payment(api, args.payment_id)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    except ERPError as exc:
        print(exc, file=sys.stderr)
        return 3 if isinstance(exc, PaymentNotFound) else 1
    print(payment.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
