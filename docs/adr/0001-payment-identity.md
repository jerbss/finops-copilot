# ADR 0001: Separate event identity from payment identity

**Status:** Accepted. Payment identity is enforced by the ledger ([#9](https://github.com/jerbss/finops-copilot/pull/9)); event identity by the webhook inbox ([#10](https://github.com/jerbss/finops-copilot/issues/10)). Applying inbox events to the ledger is [#11](https://github.com/jerbss/finops-copilot/issues/11).

## Context

An HTTP retry repeats the same event. The ERP can also emit a new event for a payment already recorded. Conversely, two payments on the same invoice can both be legitimate.

## Decision

Use two independent uniqueness constraints in PostgreSQL:

- `inbox.event_id` identifies a notification. Acknowledge receipt only after durable storage. Compare repeated IDs against the stored payload before treating them as retries.
- `payments.payment_id` identifies the business operation. In one transaction, insert the payment, update the balance only on a new insert, and mark the inbox event processed.

If an existing payment has the same invoice, currency and amount, complete the new event without changing the balance. If those fields disagree, preserve the original payment and record a conflict instead of overwriting it.

## Alternatives and consequences

Deduplicating by invoice ID would discard partial payments. Checking for an existing row in application code alone would allow concurrent workers to race. Database constraints make the decision atomic but require a stable payment ID from the ERP.

This design assumes one ERP instance. Before adding another, scope both keys by source. It does not guarantee exactly-once network delivery.

[Acceptance cases](../payment-ingestion.md)