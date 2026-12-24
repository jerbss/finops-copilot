"""Assistant routing: smallest set of sources, bounded calls, isolated sessions."""

from collections.abc import Mapping, Sequence
from datetime import date

import pytest
from fakes import ScriptedModel
from pydantic import BaseModel

import assistant
from assistant import Assistant, Plan, PolicyFinder, ToolRefused, ToolUnavailable
from explain import Action, Draft
from llm import ModelError, Reply

TODAY = date(2026, 12, 1)
POLICY = "How often can we send reminders?"
RECORD = "Is INV-1053 paid?"
MIXED = "Can we send a reminder for INV-1053?"


FRESH = {"state": "fresh", "last_success": "2026-12-01T14:00:00Z"}
RECORDS: dict[str, dict[str, object]] = {
    "get_invoice": {
        "status": "overdue",
        "recorded_outstanding_minor": 9000,
        "confirmed_outstanding_minor": 9000,
        "days_overdue": 40,
        "reasons": [],
        "sync": FRESH,
        "payments": [],
        "dispute": None,
    },
    "get_payment_history": {"payments": [], "sync": FRESH},
    "get_contact_history": {
        "contacts": [
            {"contact_id": "CON-4", "kind": "reminder", "sent_on": "2026-11-13"}
        ]
    },
    "get_customer": {"name": "Boreal Demo", "invoices": []},
    "get_sync_health": {"sync": FRESH, "pending": 0},
}
DRAFT = Draft(
    working="",
    supported=True,
    verdict="allowed",
    rules=["COL-2"],
    answer="Yes. COL-2 allows another reminder.",
)


class FakeTools:
    def __init__(self, failures: Mapping[str, Exception] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.failures = dict(failures or {})

    def call(self, name: str, arguments: dict[str, str]) -> dict[str, object]:
        self.calls.append((name, arguments))
        if name in self.failures:
            raise self.failures[name]
        return {**RECORDS[name], **arguments}


class FakePolicies:
    def __init__(self) -> None:
        self.asked: list[tuple[str, date]] = []

    def find(
        self, question: str, as_of: date, required: Sequence[str]
    ) -> list[dict[str, object]]:
        self.asked.append((question, as_of))
        return [
            {
                "section_id": "COL-2",
                "version": 2,
                "heading": "Follow-up reminders",
                "text": "At most one every 10 calendar days, up to three.",
                "source": "policies/collections.v2.md",
                "limits": {"days_between_reminders": 10, "max_reminders": 3},
            }
        ]


def plan(
    *needs: assistant.Need, rule: str | None = None, action: Action = "none"
) -> Plan:
    return Plan(
        in_scope=bool(needs),
        wants_ticket=False,
        action=action,
        policy_question=rule,
        needs=list(needs),
    )


PLANS = {
    POLICY: plan("policy", rule="reminder frequency"),
    RECORD: plan("invoice"),
    MIXED: plan("invoice", "contacts", "policy", rule="reminder rules"),
    "weather": plan(),
    "What about the contacts?": plan("contacts"),
    "Is it paid?": plan("invoice"),
    "Is the ERP in sync?": plan("sync"),
    "customer CUS-2": plan("customer"),
}


def build(
    tools: FakeTools | None = None, policies: PolicyFinder | None = None
) -> tuple[Assistant, FakeTools, ScriptedModel]:
    tools = tools or FakeTools()
    model = ScriptedModel(PLANS, DRAFT)
    helper = Assistant(model, tools, policies or FakePolicies(), today=lambda: TODAY)
    return helper, tools, model


@pytest.mark.parametrize(
    ("question", "route", "used"),
    [
        (POLICY, "policy", ["search_policies"]),
        (RECORD, "records", ["get_invoice"]),
        (MIXED, "mixed", ["get_invoice", "get_contact_history", "search_policies"]),
        ("Is the ERP in sync?", "records", ["get_sync_health"]),
        ("List invoices of customer CUS-2", "records", ["get_customer"]),
    ],
)
def test_each_question_uses_only_the_sources_it_needs(
    question: str, route: str, used: list[str]
) -> None:
    turn = build()[0].ask("s1", question)
    assert (turn.kind, turn.route) == ("answer", route)
    assert [use.name for use in turn.tools] == used
    assert {use.status for use in turn.tools} == {"ok"}


def test_permission_question_always_checks_record_contacts_and_rule() -> None:
    model = ScriptedModel({MIXED: plan("invoice", action="reminder")}, DRAFT)
    helper = Assistant(model, FakeTools(), FakePolicies(), today=lambda: TODAY)
    used = [use.name for use in helper.ask("s1", MIXED).tools]
    assert used == ["get_invoice", "get_contact_history", "search_policies"]


def test_rule_question_brings_the_policy_even_if_the_plan_forgot_it() -> None:
    model = ScriptedModel({RECORD: plan("invoice", rule="when is it overdue?")}, DRAFT)
    helper = Assistant(model, FakeTools(), FakePolicies(), today=lambda: TODAY)
    assert helper.ask("s1", RECORD).route == "mixed"


def test_out_of_scope_wins_over_requested_sources() -> None:
    odd = Plan(
        in_scope=False,
        wants_ticket=False,
        action="reminder",
        policy_question="x",
        needs=["invoice"],
    )
    tools = FakeTools()
    helper = Assistant(
        ScriptedModel({RECORD: odd}, DRAFT), tools, FakePolicies(), today=lambda: TODAY
    )
    assert helper.ask("s1", RECORD).kind == "declined"
    assert tools.calls == []


def test_unrelated_request_is_declined_without_any_lookup() -> None:
    helper, tools, _ = build()
    turn = helper.ask("s1", "What is the weather tomorrow?")
    assert (turn.kind, turn.route, turn.tools) == ("declined", "unrelated", [])
    assert tools.calls == []


def test_missing_invoice_id_is_asked_for() -> None:
    helper, tools, _ = build()
    turn = helper.ask("s1", "Is it paid?")
    assert turn.kind == "needs_input"
    assert "INV-" in turn.message
    assert tools.calls == []


def test_permission_question_without_an_id_gets_the_general_rule() -> None:
    model = ScriptedModel({"reminder": plan("invoice", action="reminder")}, DRAFT)
    tools = FakeTools()
    helper = Assistant(model, tools, FakePolicies(), today=lambda: TODAY)
    turn = helper.ask("s1", "Can I send a reminder?")
    assert (turn.kind, turn.route) == ("answer", "policy")
    # A general rule is not a recommendation about an invoice nobody named.
    assert turn.recommendation is None
    assert "INV-1052" in turn.missing[0]
    assert tools.calls == []


def test_id_comes_from_the_question_and_never_from_the_model() -> None:
    """The plan has no field for an ID, so a model cannot invent one."""
    assert not any("id" in name for name in Plan.model_fields)
    helper, tools, _ = build()
    helper.ask("s1", RECORD)
    assert tools.calls == [("get_invoice", {"invoice_id": "INV-1053"})]


def test_two_invoices_in_one_question_are_not_guessed() -> None:
    model = ScriptedModel({"or": plan("invoice")}, DRAFT)
    tools = FakeTools()
    helper = Assistant(model, tools, FakePolicies(), today=lambda: TODAY)
    turn = helper.ask("s1", "Is it INV-1051 or INV-1053 that is paid?")
    assert turn.kind == "needs_input"
    assert "one invoice" in turn.message
    assert tools.calls == []


def test_follow_up_reuses_the_invoice_of_the_same_session() -> None:
    helper, tools, _ = build()
    helper.ask("s1", RECORD)
    turn = helper.ask("s1", "What about the contacts?")
    assert turn.kind == "answer"
    assert tools.calls[-1] == ("get_contact_history", {"invoice_id": "INV-1053"})


def test_sessions_do_not_share_the_invoice() -> None:
    helper, tools, _ = build()
    helper.ask("ana", RECORD)
    assert helper.ask("bia", "What about the contacts?").kind == "needs_input"
    assert len(tools.calls) == 1


def test_tools_from_an_earlier_question_are_not_reported_again() -> None:
    helper, _, _ = build()
    helper.ask("s1", MIXED)
    turn = helper.ask("s1", POLICY)
    assert [use.name for use in turn.tools] == ["search_policies"]
    assert set(turn.evidence) == {"search_policies"}


def test_refused_lookup_is_shown_and_the_rest_continues() -> None:
    tools = FakeTools({"get_contact_history": ToolRefused("Access denied: viewer")})
    turn = build(tools)[0].ask("s1", MIXED)
    assert {u.name: u.status for u in turn.tools} == {
        "get_invoice": "ok",
        "get_contact_history": "refused",
        "search_policies": "ok",
    }
    assert "Access denied: viewer" in turn.missing
    # Asking again would not change a refusal.
    assert [name for name, _ in tools.calls].count("get_contact_history") == 1
    assert "get_contact_history" not in turn.evidence


def test_unavailable_tool_is_tried_twice_and_no_more() -> None:
    tools = FakeTools({"get_invoice": ToolUnavailable("no connection")})
    turn = build(tools)[0].ask("s1", RECORD)
    assert [name for name, _ in tools.calls] == ["get_invoice", "get_invoice"]
    assert [use.status for use in turn.tools] == ["unavailable"]
    assert turn.kind == "failed"


def test_repeated_needs_cause_one_call() -> None:
    model = ScriptedModel({RECORD: plan("invoice", "invoice", "invoice")}, DRAFT)
    tools = FakeTools()
    Assistant(model, tools, FakePolicies(), today=lambda: TODAY).ask("s1", RECORD)
    assert len(tools.calls) == 1


def test_calls_stay_within_the_budget_even_when_everything_fails() -> None:
    down = ToolUnavailable("no connection")
    names = ("get_invoice", "get_contact_history", "get_payment_history")
    tools = FakeTools(dict.fromkeys((*names, "get_sync_health", "get_customer"), down))
    needs: list[assistant.Need] = [
        "invoice",
        "payments",
        "contacts",
        "sync",
        "customer",
    ]
    model = ScriptedModel({"INV-1053": plan(*needs)}, DRAFT)
    helper = Assistant(model, tools, FakePolicies(), today=lambda: TODAY)
    turn = helper.ask("s1", "Everything on INV-1053 of CUS-2")
    assert len(tools.calls) == assistant.MAX_TOOL_CALLS
    assert turn.kind == "failed"
    assert any(use.status == "skipped" for use in turn.tools)


def test_model_failure_is_reported_without_calling_tools() -> None:
    class Broken(ScriptedModel):
        def complete[T: BaseModel](
            self, *, system: str, user: str, schema: type[T]
        ) -> Reply[T]:
            raise ModelError("The model is unavailable")

    tools = FakeTools()
    helper = Assistant(Broken({}), tools, FakePolicies(), today=lambda: TODAY)
    turn = helper.ask("s1", RECORD)
    assert (turn.kind, turn.message) == ("failed", "The model is unavailable")
    assert tools.calls == []


@pytest.mark.parametrize("question", ["", "   ", "x" * 2001])
def test_unusable_questions_are_rejected(question: str) -> None:
    with pytest.raises(ValueError, match="question"):
        build()[0].ask("s1", question)


def test_permission_answer_shows_recommendation_rule_and_freshness() -> None:
    model = ScriptedModel({MIXED: plan("invoice", action="reminder")}, DRAFT)
    helper = Assistant(model, FakeTools(), FakePolicies(), today=lambda: TODAY)
    turn = helper.ask("s1", MIXED)
    assert turn.recommendation == "may_proceed"
    [rule] = turn.citations
    assert (rule.id, rule.version) == ("COL-2", 2)
    assert turn.sync == FRESH


def test_unconfirmed_invoice_never_reaches_the_model_for_an_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    changes = {"status": "unconfirmed", "reasons": ["sync_stale"]}
    monkeypatch.setitem(RECORDS, "get_invoice", RECORDS["get_invoice"] | changes)
    model = ScriptedModel({MIXED: plan("invoice", action="reminder")}, draft=None)
    helper = Assistant(model, FakeTools(), FakePolicies(), today=lambda: TODAY)
    turn = helper.ask("s1", MIXED)
    assert turn.recommendation == "reconcile_first"
    assert len(model.prompts) == 1


def test_missing_policy_leaves_the_question_open() -> None:
    class NoPolicies(FakePolicies):
        def find(
            self, question: str, as_of: date, required: Sequence[str]
        ) -> list[dict[str, object]]:
            raise ToolUnavailable("the policy index did not answer")

    model = ScriptedModel({MIXED: plan("invoice", action="reminder")}, draft=None)
    turn = Assistant(model, FakeTools(), NoPolicies(), today=lambda: TODAY).ask(
        "s", MIXED
    )
    assert turn.recommendation == "not_enough_evidence"
    assert "could not check the policy" in turn.message
    assert any("policy index" in item for item in turn.missing)


def test_recommendation_does_not_survive_into_the_next_question() -> None:
    plans = {MIXED: plan("invoice", action="reminder"), POLICY: PLANS[POLICY]}
    helper = Assistant(
        ScriptedModel(plans, DRAFT), FakeTools(), FakePolicies(), today=lambda: TODAY
    )
    helper.ask("s1", MIXED)
    turn = helper.ask("s1", POLICY)
    assert turn.recommendation is None
    assert turn.sync is None


def test_question_cannot_reach_a_tool_that_writes() -> None:
    """The closed list has no write, so no plan can ask for one."""
    tools = {tool for tool, _ in assistant.LOOKUPS.values()}
    assert not {"create_ticket", "replay_event", "propose_ticket"} & tools
