"""Explanations: facts decide first, and every claim must be in the evidence."""

from datetime import date
from typing import Any

import pytest

import explain
from explain import Draft

TODAY = date(2026, 12, 1)
FRESH = {"state": "fresh", "last_success": "2026-12-01T14:00:00Z"}
RULES = [
    {
        "section_id": "COL-2",
        "version": 2,
        "heading": "Follow-up reminders",
        "text": "At most one follow-up every 10 calendar days, up to three.",
        "source": "policies/collections.v2.md",
        "limits": {"days_between_reminders": 10, "max_reminders": 3},
    },
    {
        "section_id": "COL-1",
        "version": 2,
        "heading": "First payment reminder",
        "text": "Send the first reminder 10 calendar days after the due date.",
        "source": "policies/collections.v2.md",
        "limits": {"first_reminder_after_days": 10},
    },
    {
        "section_id": "COL-3",
        "version": 2,
        "heading": "Suspension review",
        "text": "More than 30 calendar days overdue, after a formal notice.",
        "source": "policies/collections.v2.md",
        "limits": {"overdue_more_than_days": 30, "needs_formal_notice": True},
    },
    {
        "section_id": "DSP-1",
        "version": 1,
        "heading": "Pause during a dispute",
        "text": "Pause all reminders. See RFD-2 for refunds up to BRL 500.00.",
        "source": "policies/disputes.v1.md",
        "limits": {},
    },
]


def invoice(**changes: Any) -> dict[str, Any]:
    base = {
        "invoice_id": "INV-1053",
        "status": "overdue",
        "total_minor": 9000,
        "recorded_outstanding_minor": 9000,
        "confirmed_outstanding_minor": 9000,
        "days_overdue": 40,
        "reasons": [],
        "sync": FRESH,
        "payments": [],
        "dispute": None,
    }
    return base | changes


def evidence(**changes: Any) -> dict[str, Any]:
    return {
        "get_invoice": invoice(**changes),
        "get_contact_history": {
            "contacts": [
                {"contact_id": "CON-3", "kind": "reminder", "sent_on": "2026-11-02"},
                {"contact_id": "CON-4", "kind": "reminder", "sent_on": "2026-11-13"},
            ]
        },
        "search_policies": RULES,
    }


def draft(answer: str = "Yes, under COL-2.", **changes: Any) -> Draft:
    base = {
        "working": "",
        "supported": True,
        "verdict": "allowed",
        "rules": ["COL-2"],
        "answer": answer,
    }
    return Draft.model_validate(base | changes)


def ids(conclusion: explain.Conclusion) -> set[str]:
    return {citation.id for citation in conclusion.citations}


def test_unconfirmed_balance_asks_for_reconciliation() -> None:
    found = evidence(
        status="unconfirmed", confirmed_outstanding_minor=None, reasons=["sync_stale"]
    )
    result = explain.decide_from_facts(found, TODAY, action="reminder")
    assert result is not None
    assert result.recommendation == "reconcile_first"
    assert (
        "BRL 90.00 is recorded as outstanding, but it is not confirmed"
        in result.message
    )
    assert "last matched the ERP more than 24 hours ago" in result.message


def test_unconfirmed_balance_is_never_called_a_debt_in_plain_questions() -> None:
    found = {"get_invoice": invoice(status="unconfirmed", reasons=["never_synced"])}
    result = explain.decide_from_facts(found, TODAY, action="none")
    assert result is not None
    assert result.recommendation == "reconcile_first"


def test_waiting_notification_is_named() -> None:
    waiting = [{"event_id": "EVT-980", "payment_id": "PAY-780", "status": "dead"}]
    found = evidence(
        status="unconfirmed",
        reasons=["unapplied_notification"],
        unapplied_notifications=waiting,
    )
    result = explain.decide_from_facts(found, TODAY, action="reminder")
    assert result is not None
    assert {"EVT-980", "PAY-780"} <= ids(result)
    assert "EVT-980" in result.message


def test_paid_invoice_stops_a_reminder_and_names_the_payment() -> None:
    found = evidence(
        status="paid",
        confirmed_outstanding_minor=0,
        payments=[{"payment_id": "PAY-780", "amount_minor": 9000}],
        dispute={"dispute_id": "DIS-1", "reason": "paid", "opened_on": "2026-11-30"},
    )
    result = explain.decide_from_facts(found, TODAY, action="reminder")
    assert result is not None
    assert result.recommendation == "do_not_proceed"
    assert "PAY-780" in result.message
    assert "DIS-1 is still open" in result.message


def test_open_dispute_stops_the_action_whatever_the_model_thinks() -> None:
    dispute = {"dispute_id": "DIS-1", "reason": "paid", "opened_on": "2026-11-30"}
    result = explain.decide_from_facts(
        evidence(dispute=dispute), TODAY, action="reminder"
    )
    assert result is not None
    assert result.recommendation == "do_not_proceed"
    assert {"DIS-1", "DSP-1"} <= ids(result)


@pytest.mark.parametrize(
    "gone", ["get_invoice", "get_contact_history", "search_policies"]
)
def test_permission_needs_every_source(gone: str) -> None:
    found = evidence()
    del found[gone]
    result = explain.decide_from_facts(found, TODAY, action="reminder")
    assert result is not None
    assert result.recommendation == "not_enough_evidence"


def test_clear_facts_are_left_for_the_rules() -> None:
    assert explain.decide_from_facts(evidence(), TODAY, action="reminder") is None
    assert explain.decide_from_facts(evidence(), TODAY, action="none") is None


def test_supported_answer_carries_its_sources() -> None:
    answer = "INV-1053 has BRL 90.00 outstanding. COL-2 allows a third reminder."
    result = explain.check(draft(answer), evidence(), "", action="reminder")
    assert result.recommendation == "may_proceed"
    assert result.message == answer
    [rule] = [c for c in result.citations if c.kind == "policy"]
    assert (rule.id, rule.version, rule.source) == (
        "COL-2",
        2,
        "policies/collections.v2.md",
    )
    assert "INV-1053" in ids(result)


@pytest.mark.parametrize(
    "bad",
    [
        draft("Yes, under COL-9.", rules=["COL-9"]),
        draft("PAY-999 settled it, see COL-2."),
        draft("BRL 95.00 is outstanding. COL-2 allows it."),
        draft("Yes, you may.", rules=[]),
        draft("Refund it under RFD-2.", rules=["RFD-2"]),
        draft("Yes, under COL-2.", rules=["COL-2", "COL-9"]),
        draft("COL-2 is related, but it does not say.", supported=False),
    ],
    ids=[
        "unknown-rule",
        "unknown-payment",
        "wrong-amount",
        "no-rule",
        "only-mentioned",
        "extra-rule",
        "unsupported",
    ],
)
def test_claims_outside_the_evidence_are_withheld(bad: Draft) -> None:
    result = explain.check(bad, evidence(), "", action="reminder")
    assert result.recommendation == "not_enough_evidence"
    assert bad.answer not in result.message


def test_unsupported_policy_question_is_declined() -> None:
    result = explain.check(
        draft("Nothing.", supported=False, verdict="unclear", rules=[]),
        {"search_policies": RULES},
        "",
        action="none",
    )
    assert result.recommendation == "not_enough_evidence"
    assert result.citations == ()


def test_verdict_is_ignored_when_nobody_asked_for_permission() -> None:
    result = explain.check(
        draft("At most one every 10 days (COL-2)."),
        {"search_policies": RULES},
        "",
        action="none",
    )
    assert result.recommendation is None


def test_model_sees_amounts_and_dates_already_worked_out() -> None:
    shown = explain.for_model(evidence(confirmed_outstanding_minor=None), TODAY)
    assert '"confirmed_outstanding": "unknown"' in shown
    assert '"total": "BRL 90.00"' in shown
    assert "_minor" not in shown
    facts = explain.facts(evidence(), TODAY)
    assert facts["reminders_sent"] == 2
    assert facts["days_since_last_reminder"] == 18
    assert facts["formal_notice_recorded"] is False


def contacts(*sent: tuple[str, str]) -> dict[str, Any]:
    history = [
        {"contact_id": f"CON-{n}", "kind": kind, "sent_on": day}
        for n, (kind, day) in enumerate(sent, start=1)
    ]
    return {"get_contact_history": {"contacts": history}}


@pytest.mark.parametrize(
    ("sent", "overdue", "blocked_by"),
    [
        ([], 9, "COL-1 sets the first reminder at 10 days"),
        ([], 10, None),
        ([("reminder", "2026-11-22")], 40, "COL-2 requires 10 days between reminders"),
        ([("reminder", "2026-11-21")], 40, None),
        ([("reminder", "2026-10-01")] * 3, 60, "3 reminders were already sent"),
    ],
    ids=["too-early", "first-day", "nine-days-ago", "ten-days-ago", "maximum"],
)
def test_reminder_limits_are_checked_without_a_model(
    sent: list[tuple[str, str]], overdue: int, blocked_by: str | None
) -> None:
    found = evidence(days_overdue=overdue) | contacts(*sent)
    result = explain.decide_from_facts(found, TODAY, action="reminder")
    if blocked_by is None:
        assert result is None
        return
    assert result is not None
    assert result.recommendation == "do_not_proceed"
    assert blocked_by in result.message
    assert any(c.kind == "policy" for c in result.citations)


@pytest.mark.parametrize(
    ("sent", "overdue", "blocked_by"),
    [
        ([("formal_notice", "2026-11-10")], 30, "more than 30 days"),
        ([("reminder", "2026-11-10")], 40, "no formal notice is recorded"),
        ([("formal_notice", "2026-11-10")], 31, None),
    ],
    ids=["not-late-enough", "only-a-reminder", "ready"],
)
def test_suspension_limits_are_checked_without_a_model(
    sent: list[tuple[str, str]], overdue: int, blocked_by: str | None
) -> None:
    found = evidence(days_overdue=overdue) | contacts(*sent)
    result = explain.decide_from_facts(found, TODAY, action="suspension")
    assert (result is None) == (blocked_by is None)
    if result and blocked_by:
        assert result.recommendation == "do_not_proceed"
        assert blocked_by in result.message


def test_missing_limit_is_not_permission() -> None:
    """If the rule for this action was not found, nothing is recommended."""
    found = evidence()
    found["search_policies"] = [r for r in RULES if r["section_id"] == "DSP-1"]
    result = explain.decide_from_facts(found, TODAY, action="reminder")
    assert result is not None
    assert result.recommendation == "not_enough_evidence"


def test_model_may_hold_back_what_the_limits_allow() -> None:
    careful = draft("Wait: COL-2 may not be met.", verdict="not_allowed")
    result = explain.check(careful, evidence(), "", action="reminder")
    assert result.recommendation == "do_not_proceed"


def test_amounts_from_the_question_may_be_repeated() -> None:
    answer = draft("A refund of BRL 800.00 follows COL-2.")
    question = "Who approves a refund of BRL 800?"
    result = explain.check(answer, {"search_policies": RULES}, question, action="none")
    assert result.message == answer.answer


def test_limits_are_not_shown_to_the_model_as_text() -> None:
    assert "days_between_reminders" not in explain.for_model(evidence(), TODAY)
