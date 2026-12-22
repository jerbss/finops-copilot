"""Import a single payment from the local ERP simulator."""

import argparse
import json
import sys
from dataclasses import asdict

import httpx2 as http
from sqlalchemy.exc import SQLAlchemyError

import ledger
from erp_client import fetch_payment


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed-demo", help="Create the sample customer and invoices")
    lookup = commands.add_parser("import", help="Fetch and persist one payment")
    lookup.add_argument("payment_id")
    lookup.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    try:
        engine = ledger.database()
        if args.command == "seed-demo":
            with engine.begin() as conn:
                ledger.seed_demo(conn)
            print("Demo invoices INV-1042, INV-1043 and INV-1044 are present")
            return 0
        if not 1 <= args.port <= 65535:
            parser.error("Invalid ERP port")
        # Never hold an invoice lock while waiting on the network.
        with http.Client(
            base_url=f"http://127.0.0.1:{args.port}", trust_env=False
        ) as api:
            payment = fetch_payment(api, args.payment_id)
        with engine.begin() as conn:
            result = ledger.record_payment(conn, payment)
        print(json.dumps(payment.model_dump() | asdict(result)))
        return 0
    except SQLAlchemyError:
        print(
            "Database operation failed. Check PostgreSQL and migrations.",
            file=sys.stderr,
        )
    except (ValueError, RuntimeError) as exc:
        print(exc, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
