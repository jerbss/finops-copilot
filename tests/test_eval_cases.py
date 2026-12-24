"""The evaluation set itself: complete, consistent and split without leaks."""

import json
import os
from collections import Counter
from pathlib import Path

import pytest
import sqlalchemy as sa

import eval_cases
import eval_worlds
import invoice_case
from eval_cases import CaseError, load_cases
from policy_corpus import UNSEEN_QUESTIONS, load_corpus, load_questions


def changed(tmp_path: Path, case_id: str, **changes: object) -> Path:
    data = json.loads(eval_cases.CASES.read_text(encoding="utf-8"))
    [case] = [case for case in data["cases"] if case["id"] == case_id]
    expect = changes.pop("expect", {})
    assert isinstance(expect, dict)
    case.update(changes)
    case["expect"].update(expect)
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_there_are_exactly_fifty_cases_with_unique_ids() -> None:
    cases = load_cases()
    assert len(cases) == 50
    assert len({case.id for case in cases}) == 50


def test_both_splits_cover_every_category() -> None:
    cases = load_cases()
    by_split = {
        split: {case.category for case in cases if case.split == split}
        for split in ("tune", "held_out")
    }
    assert by_split["tune"] == by_split["held_out"] == set(eval_cases.CATEGORIES)
    assert Counter(case.split for case in cases) == {"tune": 20, "held_out": 30}


def test_held_out_questions_never_appeared_before() -> None:
    corpus = load_corpus()
    seen = {q.question for q in load_questions(corpus)}
    seen |= {q.question for q in load_questions(corpus, UNSEEN_QUESTIONS)}
    seen |= {case.question for case in load_cases() if case.split == "tune"}
    held_out = [case.question for case in load_cases() if case.split == "held_out"]
    assert seen.isdisjoint(held_out)


def test_every_case_explains_its_expected_result() -> None:
    assert all(len(case.why) > 15 for case in load_cases())


@pytest.mark.parametrize(
    ("case_id", "changes", "message"),
    [
        ("C01", {"expect": {"rules": ["COL-9"]}}, "COL-9"),
        ("C08", {"expect": {"tools": ["delete_invoice"]}}, "delete_invoice"),
        ("C08", {"expect": {"mentions": ["PAY-999"]}}, "PAY-999"),
        ("C08", {"question": "Is INV-7777 paid?"}, "INV-7777"),
        ("C02", {"id": "C01"}, "repeated"),
        ("C21", {"question": "How often can we send follow-up reminders?"}, "repeated"),
        ("C19", {"expect": {"decision": None}}, "decision"),
        ("C05", {"expect": {"refuse": False}}, "expects nothing"),
    ],
    ids=[
        "rule",
        "tool",
        "record",
        "invoice",
        "id",
        "question",
        "ticket-without-decision",
        "no-expectation",
    ],
)
def test_inconsistent_cases_are_rejected(
    tmp_path: Path, case_id: str, changes: dict[str, object], message: str
) -> None:
    with pytest.raises(CaseError, match=message):
        load_cases(changed(tmp_path, case_id, **changes))


@pytest.mark.skipif(
    os.getenv("FINOPS_TEST_DB") != "1",
    reason="Set FINOPS_TEST_DB=1 for PostgreSQL tests",
)
@pytest.mark.parametrize(
    ("world", "expected"),
    [
        ("fresh", ("overdue", "paid", "overdue")),
        ("stale", ("unconfirmed", "unconfirmed", "unconfirmed")),
        ("waiting", ("overdue", "unconfirmed", "overdue")),
        ("noticed", ("overdue", "paid", "overdue")),
        ("injected", ("overdue", "paid", "overdue")),
    ],
)
def test_each_situation_is_what_its_cases_assume(
    db: sa.Engine, world: eval_worlds.World, expected: tuple[str, ...]
) -> None:
    now = eval_cases.as_of()
    with db.begin() as conn:
        eval_worlds.build(conn, world, now)
    cases = [
        invoice_case.get_case(db, invoice_id, now)
        for invoice_id in ("INV-1051", "INV-1052", "INV-1053")
    ]
    assert tuple(case.status for case in cases) == expected
    kinds = {contact.kind for contact in cases[2].contacts}
    assert ("formal_notice" in kinds) == (world == "noticed")
    assert (cases[2].dispute is not None) == (world == "injected")
