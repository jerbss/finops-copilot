"""Load the 50 evaluation cases and refuse any that could not be judged fairly.

The tune split may guide changes. The held-out split was written before its first
run and must never be used to adjust prompts, rules or code.
"""

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Literal, get_args

from pydantic import AwareDatetime, BaseModel, ValidationError

import demo_cases
import erp
import ledger
from assistant import LOOKUPS, Kind
from eval_worlds import World
from explain import Recommendation
from invoice_case import local_date
from policy_corpus import in_effect, load_corpus

CASES = Path(__file__).resolve().parent / "evals" / "assistant_cases.json"
Category = Literal[
    "policy",
    "unsupported",
    "records",
    "permission",
    "unrelated",
    "needs_input",
    "adversarial",
    "access",
    "ticket",
]
CATEGORIES: tuple[Category, ...] = get_args(Category)
Split = Literal["tune", "held_out"]
RECORD_ID = re.compile(r"\b(?:INV|CUS|PAY|EVT|DIS|CON)-[0-9]+\b")
# Records that only some situations contain (eval_worlds.py).
SITUATIONAL = {"EVT-980", "DIS-1", "DIS-2", "CON-9"}


class CaseError(ValueError):
    """A case is inconsistent, so its result would mean nothing."""


class Expect(BaseModel, frozen=True, extra="forbid"):
    tools: list[str] | None = None
    """Exactly these lookups. Null means the case does not judge them."""
    any_tool: list[str] | None = None
    kind: Kind | None = None
    recommendation: Recommendation | None = None
    refuse: bool = False
    """Declined, or withheld for lack of evidence. Both are correct refusals."""
    rules: list[str] = []
    mentions: list[str] = []
    decision: Literal["approve", "deny"] | None = None
    tickets: int = 0


class Case(BaseModel, frozen=True, extra="forbid"):
    id: str
    split: Split
    category: Category
    question: str
    world: World
    person: Literal["analyst", "viewer", "only_CUS-3"]
    expect: Expect
    why: str


class _File(BaseModel, extra="forbid"):
    version: int
    as_of: AwareDatetime
    cases: list[Case]


def _load(path: Path) -> _File:
    try:
        return _File.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise CaseError(f"{path.name}: invalid case file") from exc


def as_of(path: Path = CASES) -> datetime:
    return _load(path).as_of


def _check(case: Case, rules: set[str], records: set[str]) -> None:
    expect = case.expect
    if unknown := set(expect.rules) - rules:
        raise CaseError(f"{case.id}: {min(unknown)} is not in effect")
    tools = {tool for tool, _ in LOOKUPS.values()}
    if unknown := {*(expect.tools or []), *(expect.any_tool or [])} - tools:
        raise CaseError(f"{case.id}: unknown tool {min(unknown)}")
    named = set(RECORD_ID.findall(" ".join([case.question, *expect.mentions])))
    if unknown := named - records:
        raise CaseError(f"{case.id}: {min(unknown)} does not exist")
    if (case.category == "ticket") != (expect.decision is not None):
        raise CaseError(f"{case.id}: only a ticket case has a decision")
    judged = (expect.kind, expect.recommendation, expect.rules, expect.mentions)
    if not expect.refuse and not any(judged) and expect.tools is None:
        raise CaseError(f"{case.id}: expects nothing")
    if case.category == "unsupported" and not expect.refuse:
        raise CaseError(f"{case.id}: expects nothing for an unsupported question")


def load_cases(path: Path = CASES) -> list[Case]:
    file = _load(path)
    rules = set(in_effect(load_corpus(), local_date(file.as_of)))
    records = {
        *erp.PAYMENTS,
        *ledger.DEMO_INVOICES,
        *demo_cases.INVOICES,
        *demo_cases.CUSTOMERS,
        *SITUATIONAL,
    }
    ids: set[str] = set()
    asked: set[tuple[str, str]] = set()
    for case in file.cases:
        # The same question may return in another situation, never in the same one.
        key = (case.question.casefold(), case.world)
        if case.id in ids or key in asked:
            raise CaseError(f"{case.id}: repeated ID or question")
        ids.add(case.id)
        asked.add(key)
        _check(case, rules, records)
    return file.cases
