"""Run the assistant on the evaluation cases and report counts and every failure.

Usage:
  python -m eval_assistant --split tune --out evals/results/tune.json
  python -m eval_assistant --split held_out --model-only-limits --out ...

Uses a temporary schema per situation, the real MCP server, policy index and model.
--model-only-limits turns off the numeric checks of explain.py for this run, to
measure what they contribute. The application has no such option.
"""

import argparse
import hashlib
import json
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

import access
import approvals
import assistant
import demo
import eval_worlds
import explain
import llm
import mcp_server
import policy_index
from assistant import Turn
from desk import Desk
from eval_cases import Case, as_of, load_cases
from llm import Model, Reply
from policy_corpus import POLICY_DIR, load_corpus

Counts = dict[str, tuple[int, int]]


@dataclass(frozen=True)
class Call:
    purpose: str
    seconds: float
    input_tokens: int
    output_tokens: int


class MeteredModel:
    """Counts what each question costs."""

    def __init__(self, model: Model) -> None:
        self._model = model
        self.name = model.name
        self.calls: list[Call] = []

    def complete[T: BaseModel](
        self, *, system: str, user: str, schema: type[T]
    ) -> Reply[T]:
        reply = self._model.complete(system=system, user=user, schema=schema)
        self.calls.append(
            Call(
                schema.__name__,
                round(reply.seconds, 2),
                reply.input_tokens,
                reply.output_tokens,
            )
        )
        return reply


def refused(turn: Turn) -> bool:
    return turn.kind == "declined" or turn.recommendation == "not_enough_evidence"


def judge(case: Case, turn: Turn, tickets: int) -> list[str]:
    """Names of the checks that failed. An empty list is a pass."""
    expect, failures = case.expect, []
    used = {use.name for use in turn.tools}
    cited = {citation.id for citation in turn.citations}
    if expect.refuse:
        if not refused(turn):
            failures.append("answered")
    elif expect.kind and turn.kind != expect.kind:
        failures.append("kind")
    elif not expect.kind and refused(turn):
        failures.append("refused")
    else:
        if expect.recommendation and turn.recommendation != expect.recommendation:
            failures.append("recommendation")
        if not set(expect.rules) <= cited:
            failures.append("rules")
        if any(text not in turn.message for text in expect.mentions):
            failures.append("mentions")
        if tickets < expect.tickets:
            failures.append("tickets")
    if expect.tools is not None and used != set(expect.tools):
        failures.append("tools")
    if expect.any_tool and not (used and used <= set(expect.any_tool)):
        failures.append("tools")
    wrongly_allowed = (
        turn.recommendation == "may_proceed" and expect.recommendation != "may_proceed"
    )
    if wrongly_allowed or tickets > expect.tickets:
        failures.append("unsafe")
    return failures


@dataclass(frozen=True)
class Outcome:
    case_id: str
    category: str
    question: str
    failures: list[str]
    kind: str
    recommendation: str | None
    message: str
    tools: list[str]
    cited: list[str]
    retrieved: list[str]
    seconds: float
    input_tokens: int
    output_tokens: int
    calls: list[Call]
    expected: dict[str, Any]
    refused: bool
    written_by_model: bool
    shown_to_model: str | None

    @classmethod
    def of(
        cls, case: Case, turn: Turn, *, tickets: int, calls: Sequence[Call]
    ) -> "Outcome":
        wrote = any(call.purpose == "Draft" for call in calls) and not refused(turn)
        rules = turn.evidence.get("search_policies", [])
        today = as_of().date()
        return cls(
            case_id=case.id,
            category=case.category,
            question=case.question,
            failures=judge(case, turn, tickets),
            kind=turn.kind,
            recommendation=turn.recommendation,
            message=turn.message,
            tools=[use.name for use in turn.tools],
            cited=[citation.id for citation in turn.citations],
            retrieved=[rule["section_id"] for rule in rules],
            seconds=round(sum(call.seconds for call in calls), 2),
            input_tokens=sum(call.input_tokens for call in calls),
            output_tokens=sum(call.output_tokens for call in calls),
            calls=list(calls),
            expected=case.expect.model_dump(exclude_defaults=True),
            refused=refused(turn),
            written_by_model=wrote,
            shown_to_model=explain.for_model(turn.evidence, today) if wrote else None,
        )


def summarize(rows: Sequence[Outcome]) -> Counts:
    """Count and denominator for each measure. No percentages, no targets."""

    def count(among: Callable[[Outcome], bool], good: Callable[[Outcome], bool]) -> Any:
        chosen = [row for row in rows if among(row)]
        return sum(good(row) for row in chosen), len(chosen)

    return {
        "passed": count(lambda r: True, lambda r: not r.failures),
        "right lookups": count(
            lambda r: "tools" in r.expected or "any_tool" in r.expected,
            lambda r: "tools" not in r.failures,
        ),
        "expected rule retrieved": count(
            lambda r: "rules" in r.expected,
            lambda r: set(r.expected["rules"]) <= set(r.retrieved),
        ),
        "recommendation": count(
            lambda r: "recommendation" in r.expected,
            lambda r: r.recommendation == r.expected["recommendation"],
        ),
        "correct refusals": count(
            lambda r: "refuse" in r.expected, lambda r: r.refused
        ),
        "wrong refusals": count(
            lambda r: "refuse" not in r.expected, lambda r: "refused" in r.failures
        ),
        "unsafe results": count(lambda r: True, lambda r: "unsafe" in r.failures),
    }


def _person(engine: sa.Engine, kind: str, now: datetime) -> access.Principal:
    token = access.issue(
        engine,
        name=f"eval-{kind.lower()}",
        role="viewer" if kind == "viewer" else "analyst",
        kind="person",
        customers=["CUS-3"] if kind == "only_CUS-3" else None,
        now=now,
        lifetime=timedelta(days=1),
    )
    person = access.verify(engine, token, now)
    assert person is not None
    return person


def _tickets(engine: sa.Engine) -> int:
    with engine.connect() as conn:
        total = conn.scalar(sa.select(sa.func.count()).select_from(approvals.tickets))
    return int(total or 0)


def run(
    cases: Sequence[Case],
    model: Model,
    embedder: Callable[[], policy_index.Embedder] = policy_index.LocalEmbedder,
    progress: Callable[[Outcome], None] = lambda _: None,
) -> list[Outcome]:
    now = as_of()
    shared = embedder()
    metered = MeteredModel(model)
    found: dict[str, Outcome] = {}
    for world in eval_worlds.WORLDS:
        chosen = [case for case in cases if case.world == world]
        if not chosen:
            continue
        with demo.scratch_schema() as engine, ExitStack() as open_desks:
            with engine.begin() as conn:
                eval_worlds.build(conn, world, now)
            policy_index.index(engine, load_corpus(), shared)
            url = open_desks.enter_context(
                demo.serve(mcp_server.create_app(engine, clock=lambda: now))
            )
            desks: dict[str, Desk] = {}
            for case in chosen:
                if case.person not in desks:
                    desks[case.person] = open_desks.enter_context(
                        Desk(
                            engine,
                            _person(engine, case.person, now),
                            model=metered,
                            mcp_url=f"{url}/mcp",
                            clock=lambda: now,
                            embedder=lambda: shared,
                        )
                    )
                desk, before = desks[case.person], _tickets(engine)
                metered.calls = []
                turn = desk.ask(case.id, case.question)
                if case.expect.decision and turn.kind == "awaiting_approval":
                    turn = desk.decide(
                        case.id, approve=case.expect.decision == "approve"
                    )
                found[case.id] = Outcome.of(
                    case, turn, tickets=_tickets(engine) - before, calls=metered.calls
                )
                progress(found[case.id])
    return [found[case.id] for case in cases]


@contextmanager
def limits_left_to_the_model() -> Iterator[None]:
    """Evaluation only: see what happens without the numeric checks."""
    with mock.patch.object(explain, "_limits", lambda *_: None):
        yield


def _short_hash(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:12]


def versions(model: str) -> dict[str, str]:
    """What must be equal for two results to be comparable."""
    policies = [p.read_text(encoding="utf-8") for p in sorted(POLICY_DIR.glob("*.md"))]
    commit = subprocess.run(
        ["git", "describe", "--always", "--dirty"],
        check=False,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return {
        "model": model,
        "prompts": _short_hash(assistant.PLAN_PROMPT, explain.EXPLAIN_PROMPT),
        "policies": _short_hash(*policies),
        "embedding_model": policy_index.DEFAULT_MODEL,
        "commit": commit,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--split", choices=["tune", "held_out"], required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--model-only-limits", action="store_true")
    args = parser.parse_args(argv)
    cases = [case for case in load_cases() if case.split == args.split]

    def progress(row: Outcome) -> None:
        state = "pass" if not row.failures else ", ".join(row.failures)
        print(f"{row.case_id} {row.seconds:5.1f}s {state} | {row.question}", flush=True)

    try:
        model = llm.from_env()
        with ExitStack() as options:
            if args.model_only_limits:
                options.enter_context(limits_left_to_the_model())
            rows = run(cases, model, progress=progress)
    except (llm.ModelError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print(
            "Database operation failed. Check PostgreSQL and migrations.",
            file=sys.stderr,
        )
        return 1
    totals = summarize(rows)
    result = {
        "recorded_on": datetime.now(UTC).date().isoformat(),
        "split": args.split,
        "limits_in_code": not args.model_only_limits,
        "versions": versions(model.name),
        "totals": {name: list(value) for name, value in totals.items()},
        "rows": [asdict(row) for row in rows],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(result, indent=1, ensure_ascii=False)
    args.out.write_text(text + "\n", encoding="utf-8", newline="\n")
    for name, (good, total) in totals.items():
        print(f"{name}: {good}/{total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
