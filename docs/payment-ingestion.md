# Payment ingestion: acceptance cases

These cases specify the first implementation milestone. They are not test results.

## Contract assumptions

The simulated ERP is the only payment source. Each payment belongs to one invoice. Amounts are positive integers in Brazilian centavos. Partial payments are allowed. Refunds and corrections require different event types and are outside this contract.

Start each case with an open invoice `INV-1042` for BRL 125.00 and no payments. Let **A** be the [first notification](../examples/payment-received.json) and **B** the [second](../examples/payment-renotified.json).

| Input or failure | Expected observable result |
| --- | --- |
| Deliver A twice | One inbox event, one payment, zero outstanding balance. |
| Deliver A and B concurrently | Two inbox events, one payment, zero outstanding balance. |
| Deliver A, then B with a different amount | Preserve the original payment and flag a conflict for review. |
| Reuse A’s event ID with a changed invoice ID | Reject the conflicting payload and preserve the original event. |
| Change A to 5,000 centavos and send a second distinct payment for 7,500 | Two payments on the same invoice, zero outstanding balance. |
| Send a zero or fractional amount | Reject before scheduling work. |
| Lose the HTTP response after persisting A | Accept the retry without scheduling a second job. |
| Crash after writing the payment but before committing the transaction | Roll back the payment and completion marker together. A retry can finish the job. |

## Verification plan

Use a real PostgreSQL instance for concurrency and rollback tests. Inspect the inbox, payment rows and invoice balance independently: a balance clamped at zero could hide an extra payment. Run the tests without network access to an ERP or model provider.

For [failure recovery in M1](https://github.com/jerbss/finops-copilot/issues/12), simulate an unavailable ERP. Verify that transient errors retry with bounded backoff, exhausted jobs remain inspectable, and an authorized replay uses the original payment identity.
