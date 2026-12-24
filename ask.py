"""Ask the assistant from the terminal.

Usage (your person token in FINOPS_TOKEN, or typed when asked):
  python -m ask "Can we send another reminder for INV-1053?"
  python -m ask "Open a ticket for INV-1053" --session morning
  python -m ask --resume --session morning
  python -m ask --forget --session morning

Needs the MCP server (FINOPS_MCP_URL, default http://127.0.0.1:8770/mcp) and a
model (see llm.py). A ticket is created only after you type approve.
"""

import argparse
import getpass
import json
import os
import sys
from datetime import UTC, datetime

from sqlalchemy.exc import SQLAlchemyError

import ledger
import llm
from access import AccessDenied, verify
from approvals import ApprovalError
from assistant import Turn
from desk import Desk

MCP_URL = "http://127.0.0.1:8770/mcp"
ADVICE = {
    "may_proceed": "you may proceed",
    "do_not_proceed": "do not proceed",
    "reconcile_first": "reconcile first",
    "not_enough_evidence": "not enough evidence",
}


def _now() -> datetime:
    return datetime.now(UTC)


def render(turn: Turn) -> str:
    """Everything needed to check the answer, not only the answer."""
    lines = [turn.message]
    if turn.recommendation:
        lines.append(f"Recommendation: {ADVICE[turn.recommendation]}")
    if turn.citations:
        sources = [
            f"{c.id} v{c.version} ({c.source})" if c.kind == "policy" else c.id
            for c in turn.citations
        ]
        lines.append(f"Sources: {', '.join(sources)}")
    if turn.sync:
        when = turn.sync["last_success"] or "never"
        lines.append(f"Records last matched the ERP: {when} ({turn.sync['state']})")
    lines += [f"Note: {item}" for item in turn.missing]
    return "\n".join(lines)


def _decide(desk: Desk, session: str, turn: Turn) -> Turn:
    assert turn.request is not None
    print("\nThis exact ticket would be created:")
    for key, value in turn.request["arguments"].items():
        print(f"  {key}: {json.dumps(value, ensure_ascii=False)}")
    answer = input("Type approve, deny or later: ").strip().lower()
    if answer not in ("approve", "deny"):
        print("Still waiting. Continue with --resume.")
        return turn
    decided = desk.decide(session, approve=answer == "approve")
    print(render(decided))
    return decided


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("question", nargs="?")
    parser.add_argument("--session", default="default")
    parser.add_argument("--resume", action="store_true", help="Return to a decision")
    parser.add_argument("--forget", action="store_true", help="Delete the session")
    args = parser.parse_args(argv)
    if sum((bool(args.question), args.resume, args.forget)) != 1:
        parser.error("Give a question, --resume or --forget")
    try:
        engine = ledger.database()
        token = os.getenv("FINOPS_TOKEN") or getpass.getpass("Your token: ")
        person = verify(engine, token, _now())
        if person is None or person.kind != "person":
            print("Use a valid person token", file=sys.stderr)
            return 1
        url = os.getenv("FINOPS_MCP_URL", MCP_URL)
        with Desk(
            engine, person, model=llm.from_env(), mcp_url=url, clock=_now
        ) as desk:
            if args.forget:
                desk.forget(args.session)
                print("Session deleted")
                return 0
            turn = (
                desk.resume(args.session)
                if args.resume
                else desk.ask(args.session, args.question)
            )
            print(render(turn))
            if turn.kind == "awaiting_approval":
                turn = _decide(desk, args.session, turn)
    except (
        AccessDenied,
        ApprovalError,
        LookupError,
        ValueError,
        llm.ModelError,
    ) as exc:
        print(exc, file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print(
            "Database operation failed. Check PostgreSQL and migrations.",
            file=sys.stderr,
        )
        return 1
    return 1 if turn.kind == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
