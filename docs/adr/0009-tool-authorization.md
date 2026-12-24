# ADR 0009: Check identity, role and customer scope on every tool call

**Status:** Accepted ([#18](https://github.com/jerbss/finops-copilot/issues/18))

## Problem

An AI agent needs invoice evidence. Database access would let it read everything, and a prompt that says "only look at customer X" is not a control. The rule has to hold even if the model is wrong or has been manipulated.

## Decision

Agents use an [MCP](https://modelcontextprotocol.io/) server with typed tools. The read tools are described here; [ADR 0010](0010-human-approval.md) covers writes. Each call passes three checks on the server:

1. **Identity.** A bearer token is looked up on every request, so an expired or revoked token fails immediately with HTTP 401.
2. **Role.** `viewer`, `analyst` and `admin` have explicit permissions. A viewer cannot read contact history or failed events.
3. **Customer scope.** A token can be limited to certain customers.

The checks live in [`case_service.py`](../../case_service.py), not in the MCP layer. The analyst workspace will use the same service, so choosing another entry point does not skip them.

Three details matter:

- A limited token gets the same answer for a hidden record and a missing one. Otherwise it could find out which IDs exist.
- When a caller may not see failed events, the field is `null`. An empty list would claim there are none.
- Expected refusals explain themselves. Unexpected errors return a generic message, and their details stay on the server.

Tokens are 256 random bits, shown once. The database stores their SHA-256 hash.

## Alternatives

- **One tool that runs SQL.** Flexible, but every rule above would have to be enforced by parsing queries.
- **Roles written inside a signed token (JWT).** No lookup per call, but a revoked token would keep working until it expires.
- **A full OAuth authorization server.** Right for remote users. Here it would add a login service to a single-machine demo.

## Limits

Tokens are issued from the command line by anyone with access to the database. The server publishes the resource metadata MCP requires, but there is no authorization server behind it, so clients must send the header themselves. It listens on `127.0.0.1` only and has no TLS or rate limit.
