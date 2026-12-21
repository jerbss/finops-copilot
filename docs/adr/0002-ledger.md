# ADR 0002: Derive the balance from payment rows

**Status:** Accepted for manual imports. This implements the payment side of [ADR 0001](0001-payment-identity.md); the webhook inbox is still planned.

## Problem

A second import of a payment must not change the balance. Two different partial payments, on the other hand, can legitimately settle the same invoice. A unique key on the invoice would reject the second payment.

## Decision

Store one row per ERP payment, keyed by `payment_id`. Each invoice references one customer. Store amounts as integer BRL centavos and derive the outstanding balance from the invoice total minus the sum of recorded payments. There is no second balance column to keep in sync.

1. Fetch and validate the payment **before** starting a database transaction.
2. Lock the invoice row with `FOR UPDATE`. At PostgreSQL `READ COMMITTED` isolation the subsequent sum sees payments committed by an earlier lock holder.
3. Reject a new overpayment. Use a unique key and `ON CONFLICT DO NOTHING` so a concurrent insert cannot create another payment. Compare the stored invoice, currency and amount before treating a conflict as a harmless replay.
4. Report success only after commit. Roll back on failure; re-running the import is safe if the client lost the response.

## Limits

Writers must follow the same lock protocol. Imports for one invoice serialize, and the indexed sum costs more than reading a cached balance. This is acceptable for a small local ledger. Records are append-only through this client. Refunds, corrections, multiple currencies, multiple ERP sources and automatic delivery are outside this decision.
