"""Bounded retries, dead-lettering and audited replay against real PostgreSQL."""

import json
import os
from collections.abc import Callable

import pytest
import sqlalchemy as sa

import ledger
import replay
import webhooks
import worker
from erp_client import ERPError, Payment

pytestmark = pytest.mark.skipif(
    os.getenv("FINOPS_TEST_DB") != "1",
    reason="Set FINOPS_TEST_DB=1 for PostgreSQL tests",
)
FULL = Payment(
    payment_id="PAY-731", invoice_id="INV-1042", amount_minor=12500, currency="BRL"
)
FAST = worker.RetryPolicy(max_attempts=3, base_seconds=1.0, cap_seconds=4.0)
OPERATORS = frozenset({"jerbss"})
events = ledger.inbox_events


def prepare(db: sa.Engine, *event_ids: str) -> sa.Engine:
    with db.begin() as conn:
        ledger.seed_demo(conn)
    store = webhooks.inbox_store(db)
    for event_id in event_ids:
        store(
            webhooks.PaymentReceived(
                event_type="payment.received.v1", event_id=event_id, **FULL.model_dump()
            )
        )
    return db


def flaky(failures: int) -> Callable[[str], Payment]:
    calls = 0

    def fetch(payment_id: str) -> Payment:
        nonlocal calls
        calls += 1
        if calls <= failures:
            raise ERPError("ERP returned HTTP 503")
        return FULL

    return fetch


def make_due(db: sa.Engine) -> None:
    past = sa.func.now() - sa.text("interval '1 second'")
    with db.begin() as conn:
        conn.execute(
            sa.update(events)
            .where(events.c.status == "pending")
            .values(claimed_until=past, next_attempt_at=past)
        )


def row(db: sa.Engine, event_id: str = "EVT-901") -> sa.Row[tuple[object, ...]]:
    with db.connect() as conn:
        return conn.execute(
            sa.select(events).where(events.c.event_id == event_id)
        ).one()


def paid(db: sa.Engine) -> list[int]:
    with db.connect() as conn:
        return list(conn.scalars(sa.select(ledger.payments.c.amount_minor)))


def test_backoff_doubles_with_jitter_and_respects_the_cap() -> None:
    policy = worker.RetryPolicy(base_seconds=2.0, cap_seconds=30.0)
    for attempt, raw in [(1, 2.0), (2, 4.0), (3, 8.0), (4, 16.0), (5, 30.0), (9, 30.0)]:
        assert policy.delay(attempt, rng=lambda: 0.0) == raw / 2
        assert policy.delay(attempt, rng=lambda: 1.0) == raw


def test_transient_failures_are_retried_until_the_payment_applies(
    db: sa.Engine,
) -> None:
    prepare(db, "EVT-901")
    fetch = flaky(failures=2)
    first = worker.drain(db, fetch, policy=FAST)
    assert [(r.status, r.attempts) for r in first] == [("deferred", 1)]
    assert row(db).next_attempt_at is not None
    assert worker.drain(db, fetch, policy=FAST) == []
    make_due(db)
    assert [r.status for r in worker.drain(db, fetch, policy=FAST)] == ["deferred"]
    make_due(db)
    [done] = worker.drain(db, fetch, policy=FAST)
    assert (done.status, done.outcome, done.attempts) == ("processed", "inserted", 3)
    assert paid(db) == [12500]


def test_exhausted_retries_dead_letter_with_a_safe_reason(db: sa.Engine) -> None:
    prepare(db, "EVT-901")
    fetch = flaky(failures=99)
    results = []
    for _ in range(FAST.max_attempts):
        results += worker.drain(db, fetch, policy=FAST)
        make_due(db)
    assert [r.status for r in results] == ["deferred", "deferred", "dead"]
    assert results[-1].detail == "Gave up after 3 attempts: ERP returned HTTP 503"
    assert worker.drain(db, fetch, policy=FAST) == []
    assert (row(db).status, paid(db)) == ("dead", [])


def test_event_that_keeps_crashing_workers_is_dead_lettered(db: sa.Engine) -> None:
    prepare(db, "EVT-901")
    for _ in range(FAST.max_attempts):
        assert worker.claim_next(db, lease_seconds=60) is not None
        make_due(db)

    def must_not_fetch(payment_id: str) -> Payment:
        raise AssertionError("A poisoned event reached the ERP again")

    [result] = worker.drain(db, must_not_fetch, policy=FAST)
    assert result.status == "dead"
    assert "did not finish" in (result.detail or "")


def test_permanent_problems_are_not_retried(db: sa.Engine) -> None:
    prepare(db, "EVT-901")
    mismatch = FULL.model_copy(update={"amount_minor": 1})
    [result] = worker.drain(db, lambda _: mismatch, policy=FAST)
    assert (result.status, result.attempts) == ("needs_review", 1)
    make_due(db)
    assert worker.drain(db, lambda _: FULL, policy=FAST) == []


def test_requeue_is_audited_and_applies_once(db: sa.Engine) -> None:
    prepare(db, "EVT-901")
    for _ in range(FAST.max_attempts):
        worker.drain(db, flaky(failures=99), policy=FAST)
        make_due(db)
    decision = replay.requeue(
        db, "EVT-901", actor="jerbss", reason="ERP restored", operators=OPERATORS
    )
    assert decision == "requeued"
    assert (row(db).status, row(db).attempts) == ("pending", 0)
    [result] = worker.drain(db, lambda _: FULL, policy=FAST)
    assert result.outcome == "inserted"
    assert paid(db) == [12500]
    [audit] = audits(db)
    assert audit == {
        "event_id": "EVT-901",
        "actor": "jerbss",
        "reason": "ERP restored",
        "decision": "requeued",
        "previous_status": "dead",
        "previous_attempts": 3,
        "previous_detail": "Gave up after 3 attempts: ERP returned HTTP 503",
    }


def test_replaying_completed_work_is_refused(db: sa.Engine) -> None:
    prepare(db, "EVT-901")
    worker.drain(db, lambda _: FULL, policy=FAST)
    decision = replay.requeue(
        db, "EVT-901", actor="jerbss", reason="double check", operators=OPERATORS
    )
    assert decision == "refused_status"
    assert row(db).status == "processed"
    assert worker.drain(db, lambda _: FULL, policy=FAST) == []
    assert paid(db) == [12500]
    assert [a["decision"] for a in audits(db)] == ["refused_status"]


def test_requeued_duplicate_does_not_add_a_payment(db: sa.Engine) -> None:
    prepare(db, "EVT-901", "EVT-902")
    with db.begin() as conn:
        conn.execute(
            sa.update(events)
            .where(events.c.event_id == "EVT-902")
            .values(status="dead", detail="Gave up after 5 attempts: timeout")
        )
    assert [r.outcome for r in worker.drain(db, lambda _: FULL)] == ["inserted"]
    replay.requeue(db, "EVT-902", actor="jerbss", reason="retry", operators=OPERATORS)
    assert [r.outcome for r in worker.drain(db, lambda _: FULL)] == ["duplicate"]
    assert paid(db) == [12500]


def test_unauthorized_replay_is_refused_and_audited(db: sa.Engine) -> None:
    prepare(db, "EVT-901")
    worker.drain(db, lambda _: FULL.model_copy(update={"amount_minor": 1}))
    decision = replay.requeue(
        db, "EVT-901", actor="mallory", reason="let me in", operators=OPERATORS
    )
    assert decision == "refused_unauthorized"
    assert row(db).status == "needs_review"
    assert [(a["actor"], a["decision"]) for a in audits(db)] == [
        ("mallory", "refused_unauthorized")
    ]


@pytest.mark.parametrize(
    ("event_id", "actor", "reason", "error"),
    [
        ("EVT-404", "jerbss", "valid reason", LookupError),
        ("EVT-901", "jerbss", "  ", ValueError),
        ("EVT-901", "not a name!", "valid reason", ValueError),
        ("901", "jerbss", "valid reason", ValueError),
    ],
)
def test_invalid_replay_requests_change_nothing(
    db: sa.Engine, event_id: str, actor: str, reason: str, error: type[Exception]
) -> None:
    prepare(db, "EVT-901")
    with pytest.raises(error):
        replay.requeue(db, event_id, actor=actor, reason=reason, operators=OPERATORS)
    assert audits(db) == []
    assert row(db).status == "pending"


def test_audit_trail_is_append_only(db: sa.Engine) -> None:
    prepare(db, "EVT-901")
    replay.requeue(db, "EVT-901", actor="mallory", reason="probe", operators=OPERATORS)
    for statement in (
        sa.delete(ledger.inbox_replays),
        sa.update(ledger.inbox_replays).values(actor="x"),
    ):
        with pytest.raises(sa.exc.DBAPIError, match="append-only"), db.begin() as conn:
            conn.execute(statement)
    assert len(audits(db)) == 1


def test_cli_lists_attention_items_and_requeues(
    db: sa.Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare(db, "EVT-901")
    worker.drain(
        db, lambda _: FULL.model_copy(update={"currency": "BRL", "amount_minor": 2})
    )
    monkeypatch.setattr(ledger, "database", lambda: db)
    monkeypatch.setattr(replay, "operators_from_env", lambda: OPERATORS)
    assert replay.main(["list"]) == 0
    [item] = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert item["event_id"] == "EVT-901" and item["status"] == "needs_review"
    assert "amount_minor" in item["detail"]
    args = ["requeue", "EVT-901", "--actor", "jerbss", "--reason", "ERP corrected"]
    assert replay.main(args) == 0
    assert "requeued" in capsys.readouterr().out
    assert replay.main([*args[:3], "mallory", *args[4:]]) == 2


def audits(db: sa.Engine) -> list[dict[str, object]]:
    replays = ledger.inbox_replays
    columns = [
        replays.c.event_id,
        replays.c.actor,
        replays.c.reason,
        replays.c.decision,
        replays.c.previous_status,
        replays.c.previous_attempts,
        replays.c.previous_detail,
    ]
    with db.connect() as conn:
        rows = conn.execute(sa.select(*columns).order_by(replays.c.replay_id))
        return [dict(r._mapping) for r in rows]
