"""Sign a payment event file and deliver it to the local webhook receiver."""

import argparse
import sys
import time
from pathlib import Path

import httpx2 as http

import webhooks


def deliver(
    api: http.Client, body: bytes, secret: bytes, timestamp: int
) -> http.Response:
    headers = {
        "Content-Type": "application/json",
        **webhooks.signature_headers(secret, timestamp, body),
    }
    return api.post(webhooks.PATH, content=body, headers=headers)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("event_file", type=Path, help="examples/payment-received.json")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535")
    try:
        body = args.event_file.read_bytes()
        secret = webhooks.load_secret()
        with http.Client(
            base_url=f"http://127.0.0.1:{args.port}", trust_env=False, timeout=5.0
        ) as api:
            response = deliver(api, body, secret, int(time.time()))
    except (OSError, RuntimeError, http.RequestError) as exc:
        print(f"Delivery failed: {exc}", file=sys.stderr)
        return 1
    print(f"HTTP {response.status_code} {response.text}")
    return 0 if response.is_success else 1


if __name__ == "__main__":
    raise SystemExit(main())
