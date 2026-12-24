"""Who is calling, and what they may do. Tokens for the local MCP server and UI.

Usage:
  python -m access issue --name ana --role analyst [--customer CUS-3] [--days 30]
  python -m access revoke 3

The token is shown once. Only its SHA-256 hash is stored; that is enough because
the token is 256 random bits, not a password someone chose.
"""

import argparse
import hashlib
import re
import secrets
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, get_args

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

import ledger

Role = Literal["viewer", "analyst", "admin"]
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,38}")

_VIEWER = {"get_customer", "get_invoice", "get_payment_history", "get_sync_health"}
_ANALYST = _VIEWER | {"get_contact_history", "see_failed_events"}
PERMISSIONS: dict[Role, frozenset[str]] = {
    "viewer": frozenset(_VIEWER),
    "analyst": frozenset(_ANALYST),
    "admin": frozenset(_ANALYST),
}

access_tokens = sa.Table(
    "access_tokens",
    ledger.metadata,
    sa.Column("token_id", sa.BigInteger, sa.Identity(), primary_key=True),
    sa.Column("token_hash", sa.Text, nullable=False),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("role", sa.Text, nullable=False),
    # Null covers every customer.
    sa.Column("customers", sa.ARRAY(sa.Text)),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("revoked_at", sa.DateTime(timezone=True)),
    sa.CheckConstraint(
        "role IN ('viewer', 'analyst', 'admin')", name="token_role_known"
    ),
    sa.UniqueConstraint("token_hash", name="token_hash_unique"),
)


class AccessDenied(PermissionError):
    """The caller is known but not allowed to do this."""


@dataclass(frozen=True)
class Principal:
    token_id: int
    name: str
    role: Role
    customers: frozenset[str] | None
    expires_at: datetime

    def require(self, action: str) -> None:
        if action not in PERMISSIONS[self.role]:
            raise AccessDenied(f"Access denied: {self.role} cannot use {action}")

    def covers(self, customer_id: str) -> bool:
        return self.customers is None or customer_id in self.customers


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue(
    engine: sa.Engine,
    *,
    name: str,
    role: Role,
    customers: Sequence[str] | None,
    now: datetime,
    lifetime: timedelta,
) -> str:
    if not NAME.fullmatch(name):
        raise ValueError("Invalid name")
    token = f"fin_{secrets.token_urlsafe(32)}"
    with engine.begin() as conn:
        if customers is not None:
            known = set(conn.scalars(sa.select(ledger.customers.c.customer_id)))
            unknown = sorted(set(customers) - known)
            if unknown or not customers:
                raise ValueError(f"Unknown customer: {', '.join(unknown) or 'none'}")
        conn.execute(
            sa.insert(access_tokens).values(
                token_hash=_digest(token),
                name=name,
                role=role,
                customers=None if customers is None else sorted(set(customers)),
                created_at=now,
                expires_at=now + lifetime,
            )
        )
    return token


def verify(engine: sa.Engine, token: str, now: datetime) -> Principal | None:
    table = access_tokens.c
    with engine.connect() as conn:
        row = conn.execute(
            sa.select(access_tokens).where(
                table.token_hash == _digest(token),
                table.expires_at > now,
                table.revoked_at.is_(None),
            )
        ).one_or_none()
    if row is None:
        return None
    scope = None if row.customers is None else frozenset(row.customers)
    return Principal(row.token_id, row.name, row.role, scope, row.expires_at)


def revoke(engine: sa.Engine, token_id: int, now: datetime) -> bool:
    with engine.begin() as conn:
        changed = conn.execute(
            sa.update(access_tokens)
            .where(
                access_tokens.c.token_id == token_id,
                access_tokens.c.revoked_at.is_(None),
            )
            .values(revoked_at=now)
            .returning(access_tokens.c.token_id)
        ).first()
    return changed is not None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser("issue", help="Create a token and show it once")
    new.add_argument("--name", required=True)
    new.add_argument("--role", required=True, choices=get_args(Role))
    new.add_argument("--customer", action="append", help="Limit to this customer")
    new.add_argument("--days", type=int, default=30)
    old = commands.add_parser("revoke", help="Stop a token from working")
    old.add_argument("token_id", type=int)
    args = parser.parse_args(argv)
    now = datetime.now(UTC)
    try:
        engine = ledger.database()
        if args.command == "revoke":
            if not revoke(engine, args.token_id, now):
                print("No active token with this ID", file=sys.stderr)
                return 1
            print(f"Token {args.token_id} revoked")
            return 0
        if not 1 <= args.days <= 365:
            parser.error("Choose between 1 and 365 days")
        token = issue(
            engine,
            name=args.name,
            role=args.role,
            customers=args.customer,
            now=now,
            lifetime=timedelta(days=args.days),
        )
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print(
            "Database operation failed. Check PostgreSQL and migrations.",
            file=sys.stderr,
        )
        return 1
    print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
