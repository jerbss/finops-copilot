import threading
import time
from typing import Literal

from fastapi import FastAPI, HTTPException, Path, Query
from pydantic import BaseModel, Field

app = FastAPI(
    title="FinOps | Simulated ERP",
    description="Synthetic data only. Try PAY-731, or list every payment.",
)


class Payment(BaseModel):
    payment_id: str
    invoice_id: str
    amount_minor: int = Field(gt=0, description="Amount in Brazilian centavos")
    currency: Literal["BRL"]


class PaymentPage(BaseModel):
    items: list[Payment]
    next_cursor: str | None = Field(description="Pass as `after` for the next page")


def _payment(payment_id: str, invoice_id: str, amount_minor: int) -> Payment:
    return Payment(
        payment_id=payment_id,
        invoice_id=invoice_id,
        amount_minor=amount_minor,
        currency="BRL",
    )


# Synthetic records. INV-1043 is settled by two partial payments; INV-1099 is
# unknown to FinOps on purpose.
PAYMENTS = {
    p.payment_id: p
    for p in (
        _payment("PAY-731", "INV-1042", 12500),
        _payment("PAY-740", "INV-1043", 10000),
        _payment("PAY-741", "INV-1043", 20000),
        _payment("PAY-750", "INV-1044", 8000),
        _payment("PAY-760", "INV-1099", 4000),
        _payment("PAY-770", "INV-1051", 6000),
        _payment("PAY-780", "INV-1052", 18000),
    )
}
PAYMENT_ID = "^PAY-[0-9]+$"


def _sequence(payment_id: str) -> int:
    return int(payment_id.removeprefix("PAY-"))


# Demo-only fault injection: fail the next N payment lookups.
TIMEOUT_DELAY_SECONDS = 6.0  # longer than the FinOps client's 5-second timeout


class Outage(BaseModel):
    remaining: int = Field(default=1, ge=0, le=100)
    mode: Literal["error", "timeout"] = "error"


_outage = Outage(remaining=0)
_outage_lock = threading.Lock()


def _next_fault() -> str | None:
    global _outage
    with _outage_lock:
        if _outage.remaining == 0:
            return None
        _outage = _outage.model_copy(update={"remaining": _outage.remaining - 1})
        return _outage.mode


@app.post("/simulate/outage", status_code=204, summary="Fail upcoming lookups (demo)")
def simulate_outage(outage: Outage) -> None:
    global _outage
    with _outage_lock:
        _outage = outage


def _apply_fault() -> None:
    fault = _next_fault()
    if fault == "error":
        raise HTTPException(status_code=503, detail="Simulated ERP outage")
    if fault == "timeout":
        time.sleep(TIMEOUT_DELAY_SECONDS)


@app.get("/payments", responses={503: {"description": "Simulated outage"}})
def list_payments(
    after: str | None = Query(default=None, pattern=PAYMENT_ID),
    limit: int = Query(default=50, ge=1, le=100),
) -> PaymentPage:
    """Payments in ERP sequence order, keyset-paginated by payment ID."""
    _apply_fault()
    start = _sequence(after) if after else -1
    ordered = sorted(
        (p for p in PAYMENTS.values() if _sequence(p.payment_id) > start),
        key=lambda p: _sequence(p.payment_id),
    )
    items = ordered[:limit]
    more = len(ordered) > limit
    return PaymentPage(items=items, next_cursor=items[-1].payment_id if more else None)


@app.get(
    "/payments/{payment_id}",
    responses={
        404: {"description": "Payment not found"},
        503: {"description": "Simulated outage"},
    },
)
def get_payment(payment_id: str = Path(pattern=PAYMENT_ID)) -> Payment:
    _apply_fault()
    payment = PAYMENTS.get(payment_id)
    if payment is None:
        raise HTTPException(status_code=404, detail="Payment not found")
    return payment
