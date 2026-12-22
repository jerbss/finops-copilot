import threading
import time
from typing import Literal

from fastapi import FastAPI, HTTPException, Path
from pydantic import BaseModel, Field

app = FastAPI(
    title="FinOps | Simulated ERP", description="Synthetic data only. Try PAY-731."
)


class Payment(BaseModel):
    payment_id: str
    invoice_id: str
    amount_minor: int = Field(gt=0, description="Amount in Brazilian centavos")
    currency: Literal["BRL"]


PAYMENTS = {
    "PAY-731": Payment(
        payment_id="PAY-731", invoice_id="INV-1042", amount_minor=12500, currency="BRL"
    )
}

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


@app.get(
    "/payments/{payment_id}",
    responses={
        404: {"description": "Payment not found"},
        503: {"description": "Simulated outage"},
    },
)
def get_payment(payment_id: str = Path(pattern="^PAY-[0-9]+$")) -> Payment:
    fault = _next_fault()
    if fault == "error":
        raise HTTPException(status_code=503, detail="Simulated ERP outage")
    if fault == "timeout":
        time.sleep(TIMEOUT_DELAY_SECONDS)
    payment = PAYMENTS.get(payment_id)
    if payment is None:
        raise HTTPException(status_code=404, detail="Payment not found")
    return payment
