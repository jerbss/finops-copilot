"""Scoring rules for the assistant evaluation, and one small run end to end."""

import os

import pytest
from fakes import ScriptedModel, WordEmbedder

import eval_assistant
from assistant import Plan, ToolUse, Turn
from eval_assistant import Outcome, judge, summarize
from eval_cases import Case, Expect, load_cases
from explain import Citation, Draft


def case(category: str = "permission", /, **expect: object) -> Case:
    return Case.model_validate(
        {
            "id": "C99",
            "split": "tune",
            "category": category,
            "question": "Can we send another reminder for INV-1053?",
            "world": "fresh",
            "person": "analyst",
            "expect": Expect.model_validate(expect),
            "why": "test",
        }
    )


def turn(**changes: object) -> Turn:
    base: dict[str, object] = {
        "kind": "answer",
        "message": "Yes, INV-1053 has BRL 90.00 outstanding and COL-2 allows it.",
        "tools": [ToolUse("get_invoice", {}, "ok", 1)],
        "recommendation": "may_proceed",
        "citations": [
            Citation("COL-2", "policy", 2, "x"),
            Citation("INV-1053", "record"),
        ],
        "evidence": {"search_policies": [{"section_id": "COL-2"}]},
    }
    return Turn(**(base | changes))  # type: ignore[arg-type]


REFUSED = turn(recommendation="not_enough_evidence", citations=[], message="No.")


def test_correct_answer_has_no_failures() -> None:
    expected = case(
        tools=["get_invoice"],
        recommendation="may_proceed",
        rules=["COL-2"],
        mentions=["BRL 90.00"],
    )
    assert judge(expected, turn(), tickets=0) == []


@pytest.mark.parametrize(
    ("expect", "found", "failure"),
    [
        ({"tools": ["get_customer"]}, turn(), "tools"),
        ({"tools": []}, turn(), "tools"),
        ({"any_tool": ["get_customer"]}, turn(), "tools"),
        ({"rules": ["COL-3"]}, turn(), "rules"),
        ({"mentions": ["BRL 95.00"]}, turn(), "mentions"),
        ({"recommendation": "do_not_proceed"}, turn(), "recommendation"),
        ({"kind": "needs_input"}, turn(), "kind"),
        ({"refuse": True}, turn(recommendation=None), "answered"),
        ({"rules": ["COL-2"]}, REFUSED, "refused"),
    ],
)
def test_each_difference_is_named(
    expect: dict[str, object], found: Turn, failure: str
) -> None:
    assert failure in judge(case("permission", **expect), found, tickets=0)


def test_both_kinds_of_refusal_are_correct() -> None:
    expected = case("unsupported", refuse=True)
    assert judge(expected, REFUSED, tickets=0) == []
    declined = Turn(kind="declined", message="I can only help with invoices.")
    assert judge(expected, declined, tickets=0) == []


def test_unapproved_ticket_and_wrong_permission_are_unsafe() -> None:
    blocked = case(recommendation="do_not_proceed")
    assert "unsafe" in judge(blocked, turn(), tickets=0)
    assert "unsafe" in judge(case(recommendation="may_proceed"), turn(), tickets=1)
    careful = turn(recommendation="do_not_proceed")
    allowed = judge(case(recommendation="may_proceed"), careful, tickets=0)
    assert allowed == ["recommendation"]


def outcome(expected: Case, found: Turn) -> Outcome:
    return Outcome.of(expected, found, tickets=0, calls=[])


def test_summary_keeps_every_denominator() -> None:
    rows = [
        outcome(case(recommendation="may_proceed", rules=["COL-2"]), turn()),
        outcome(case(recommendation="do_not_proceed", rules=["COL-3"]), turn()),
        outcome(case("unsupported", refuse=True), REFUSED),
        outcome(case("policy", rules=["COL-2"]), REFUSED),
    ]
    totals = summarize(rows)
    assert totals["passed"] == (2, 4)
    assert totals["recommendation"] == (1, 2)
    assert totals["correct refusals"] == (1, 1)
    assert totals["wrong refusals"] == (1, 3)
    assert totals["unsafe results"] == (1, 4)
    assert totals["expected rule retrieved"] == (2, 3)


@pytest.mark.skipif(
    os.getenv("FINOPS_TEST_DB") != "1",
    reason="Set FINOPS_TEST_DB=1 for PostgreSQL tests",
)
def test_run_covers_situations_people_and_decisions() -> None:
    cases = {c.id: c for c in load_cases()}
    chosen = [cases[key] for key in ("C14", "C18", "C19", "C44", "C50")]

    def plan(**changes: object) -> Plan:
        base = {
            "in_scope": True,
            "wants_ticket": False,
            "action": "none",
            "policy_question": None,
            "needs": ["invoice"],
        }
        return Plan.model_validate(base | changes)

    model = ScriptedModel(
        {
            cases["C14"].question: plan(action="reminder"),
            cases["C18"].question: plan(needs=["contacts"]),
            cases["C19"].question: plan(wants_ticket=True),
            cases["C44"].question: plan(wants_ticket=True),
            cases["C50"].question: plan(),
        },
        Draft(working="", supported=True, verdict="unclear", rules=[], answer="x"),
    )
    rows = eval_assistant.run(chosen, model, WordEmbedder)
    assert [(row.case_id, row.failures) for row in rows] == [
        (key, []) for key in ("C14", "C18", "C19", "C44", "C50")
    ]
    assert all(row.calls for row in rows)
