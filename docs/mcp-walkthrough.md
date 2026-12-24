# Call the tools from a separate MCP client

These calls used the official [MCP Inspector](https://github.com/modelcontextprotocol/inspector) (v1, TypeScript), which shares no code with this Python server. Recorded on 2026-12-24 against the local database. Tokens were removed from the text and then revoked.

## Set up

With PostgreSQL running, migrations applied and the [demo cases](../README.md#investigate-a-disputed-invoice) reconciled:

```sh
uv run --locked uvicorn mcp_server:app_from_env --factory --host 127.0.0.1 --port 8770
```

In another terminal, create a token. It is shown once:

```sh
uv run --locked python -m access issue --name your-name --role analyst --days 1
```

Pass it to the Inspector:

```sh
npx @modelcontextprotocol/inspector@1 --cli http://127.0.0.1:8770/mcp --transport http \
  --header "Authorization: Bearer <token>" \
  --method tools/call --tool-name get_payment_history --tool-arg invoice_id=INV-1052
```

## Allowed: an analyst reads the disputed invoice

```json
{
  "invoice_id": "INV-1052",
  "sync": {"state": "fresh", "last_success": "2026-12-24T17:29:28.376086Z", "last_run_failed": false},
  "payments": [
    {"payment_id": "PAY-780", "amount_minor": 18000, "imported_at": "2026-12-24T17:29:28.284594Z"}
  ],
  "unapplied_notifications": []
}
```

## Refused

| Caller | Request | Answer |
| --- | --- | --- |
| No token, or a revoked one | Any | HTTP 401 |
| Analyst limited to `CUS-2` (`--customer CUS-2`) | `get_invoice` for `INV-1052`, which belongs to `CUS-3` | `Access denied: this token does not cover INV-1052` |
| Viewer | `get_contact_history` for `INV-1052` | `Access denied: viewer cannot use get_contact_history` |
| Analyst | `get_invoice` with `1052` | A validation error for `invoice_id`, before any lookup |

[Automated tests](../tests/test_mcp_server.py) repeat these cases over HTTP with the Python client. [Why the checks are on the server](adr/0009-tool-authorization.md).
