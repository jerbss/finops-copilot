"""PostgreSQL integration tests. Each test owns an isolated schema."""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import httpx2 as http
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import ledger
import sync_payment
from erp_client import Payment

pytestmark = pytest.mark.skipif(
    os.getenv("FINOPS_TEST_DB") != "1",
    reason="Set FINOPS_TEST_DB=1 for PostgreSQL tests",
)


def migration_config(conn: sa.Connection) -> Config:
    config = Config("alembic.ini")
    config.attributes["connection"] = conn
    return config


@pytest.fixture
def db() -> Iterator[sa.Engine]:
    schema = f"test_{uuid4().hex}"
    admin = ledger.database()
    with admin.begin() as conn:
        conn.execute(sa.schema.CreateSchema(schema))
    engine = sa.create_engine(
        admin.url,
        connect_args={"options": f"-csearch_path={schema}", "connect_timeout": 5},
    )
    try:
        with engine.begin() as conn:
            assert conn.scalar(sa.text("SELECT current_schema()")) == schema
            command.upgrade(migration_config(conn), "head")
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(sa.schema.DropSchema(schema, cascade=True))
        admin.dispose()


def test_migration_round_trip(db: sa.Engine) -> None:
    expected = {"customers", "invoices", "payments"}
    with db.begin() as conn:
        config = migration_config(conn)
        assert expected <= set(sa.inspect(conn).get_table_names())
        command.downgrade(config, "base")
        assert not expected.intersection(sa.inspect(conn).get_table_names())
        command.upgrade(config, "head")
        assert expected <= set(sa.inspect(conn).get_table_names())


def test_demo_seed_is_repeatable_and_does_not_pay_invoice(db: sa.Engine) -> None:
    with db.begin() as conn:
        ledger.seed_demo(conn)
        ledger.seed_demo(conn)
        assert (
            conn.scalar(sa.select(sa.func.count()).select_from(ledger.customers)) == 1
        )
        assert conn.scalar(sa.select(ledger.invoices.c.total_minor)) == 12500
        assert conn.scalar(sa.select(sa.func.count()).select_from(ledger.payments)) == 0


FULL = Payment(
    payment_id="PAY-731", invoice_id="INV-1042", amount_minor=12500, currency="BRL"
)


def test_import_is_durable_and_caller_controls_rollback(db: sa.Engine) -> None:
    with db.begin() as conn:
        ledger.seed_demo(conn)
    with db.connect() as conn, conn.begin() as tx:
        assert ledger.record_payment(conn, FULL).balance_minor == 0
        tx.rollback()
    with db.begin() as conn:
        assert conn.scalar(sa.select(ledger.payments.c.payment_id)) is None
        assert ledger.record_payment(conn, FULL).status == "inserted"
    with db.connect() as conn:
        assert conn.scalar(sa.select(ledger.payments.c.amount_minor)) == 12500


def test_concurrent_replay_applies_payment_once(db: sa.Engine) -> None:
    with db.begin() as conn:
        ledger.seed_demo(conn)
    start = Barrier(2, timeout=10)

    def worker() -> ledger.ImportResult:
        with db.begin() as conn:
            start.wait()
            return ledger.record_payment(conn, FULL)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker) for _ in range(2)]
        outcomes = [f.result(timeout=15) for f in futures]
    assert sorted(x.status for x in outcomes) == ["duplicate", "inserted"]
    assert all(x.balance_minor == 0 for x in outcomes)
    with db.connect() as conn:
        assert conn.execute(
            sa.select(ledger.payments.c.amount_minor)
        ).scalars().all() == [12500]


def test_conflicting_replay_is_not_a_duplicate(db: sa.Engine) -> None:
    with db.begin() as conn:
        ledger.seed_demo(conn)
        ledger.record_payment(conn, FULL)
        with pytest.raises(ValueError, match="conflict"):
            ledger.record_payment(conn, FULL.model_copy(update={"amount_minor": 100}))
        assert conn.scalar(sa.select(ledger.payments.c.amount_minor)) == 12500


def test_unknown_invoice_and_excess_payment_do_not_create_rows(db: sa.Engine) -> None:
    with db.begin() as conn:
        ledger.seed_demo(conn)
        with pytest.raises(ValueError, match="Unknown invoice"):
            ledger.record_payment(
                conn, FULL.model_copy(update={"invoice_id": "INV-99"})
            )
        with pytest.raises(ValueError, match="exceeds"):
            ledger.record_payment(conn, FULL.model_copy(update={"amount_minor": 12501}))
        assert conn.scalar(sa.select(sa.func.count()).select_from(ledger.payments)) == 0


def test_two_distinct_partial_payments_settle_one_invoice(db: sa.Engine) -> None:
    with db.begin() as conn:
        ledger.seed_demo(conn)
        first = FULL.model_copy(update={"amount_minor": 5000})
        second = FULL.model_copy(update={"amount_minor": 7500, "payment_id": "PAY-732"})
        assert ledger.record_payment(conn, first).balance_minor == 7500
        assert ledger.record_payment(conn, second).balance_minor == 0
        assert conn.scalar(sa.select(sa.func.count()).select_from(ledger.payments)) == 2


@pytest.mark.parametrize(
    "changes",
    [
        {"amount_minor": 0},
        {"currency": "USD"},
        {"invoice_id": "INV-999"},
        {"payment_id": "invalid"},
    ],
)
def test_database_constraints_reject_invalid_rows(
    db: sa.Engine, changes: dict[str, object]
) -> None:
    with db.begin() as conn:
        ledger.seed_demo(conn)
        with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
            conn.execute(ledger.payments.insert().values(FULL.model_dump() | changes))


def test_cli_imports_only_on_success(
    db: sa.Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(ledger, "database", lambda: db)

    def fetch(api: http.Client, payment_id: str) -> Payment:
        assert payment_id == "PAY-731"
        return FULL

    monkeypatch.setattr(sync_payment, "fetch_payment", fetch)
    assert sync_payment.main(["seed-demo"]) == 0
    assert sync_payment.main(["import", "PAY-731"]) == 0
    assert "inserted" in capsys.readouterr().out
    assert sync_payment.main(["import", "PAY-731"]) == 0
    assert "duplicate" in capsys.readouterr().out
