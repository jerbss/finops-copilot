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


@app.get(
    "/payments/{payment_id}", responses={404: {"description": "Payment not found"}}
)
def get_payment(payment_id: str = Path(pattern="^PAY-[0-9]+$")) -> Payment:
    payment = PAYMENTS.get(payment_id)
    if payment is None:
        raise HTTPException(status_code=404, detail="Payment not found")
    return payment
