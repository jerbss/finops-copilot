# ADR 0003: Authenticate webhooks with an HMAC over the raw body

**Status:** Accepted for the simulated ERP ([#10](https://github.com/jerbss/finops-copilot/issues/10))

## Problem

The receiver is an open HTTP endpoint. Anyone who can reach it could submit a "payment received" event. The receiver must establish that the ERP sent the exact bytes it is about to store, without depending on network location.

## Decision

The ERP and FinOps share a secret of at least 32 characters, stored in the ignored `.env` file. Each request carries:

- `X-FinOps-Timestamp`: Unix seconds at signing time.
- `X-FinOps-Signature`: `v1=` followed by the hex HMAC-SHA256 of `timestamp + "." + raw body`.

The receiver checks the body size first, then the timestamp window of ±5 minutes, then the signature with a constant-time comparison, and only then parses JSON. A signed but invalid event is rejected with `422`. Only a committed inbox row produces a `2xx` response.

## Alternatives

- **Signing parsed JSON:** reformatting or key reordering would break verification, and parsing untrusted input would happen before authentication.
- **IP allow-listing alone:** depends on deployment topology and does not bind the content.
- **mTLS:** stronger transport identity but heavier for a local portfolio demo. It can complement this scheme later.

## Consequences

A captured request can be replayed inside the five-minute window. Replays are harmless because the inbox deduplicates by event ID and compares content. A secret leak allows forged events; rotation would require supporting two secrets during the transition, which is not implemented. Clock skew beyond five minutes causes `401` responses.