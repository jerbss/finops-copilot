"""Load the versioned policy corpus and its reference questions.

Each file in policies/ is one version of one document: TOML metadata between
+++ lines, then sections headed "## <SECTION-ID> <title>". A section keeps its ID
across versions; the effective dates decide which version applies on a given day.
"""

import json
import re
import tomllib
from collections import defaultdict
from collections.abc import Iterable
from datetime import date
from itertools import pairwise
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

ROOT = Path(__file__).resolve().parent
POLICY_DIR = ROOT / "policies"
QUESTIONS = ROOT / "evals" / "policy_questions.json"
# Written after the cutoff was chosen and never used to adjust it.
UNSEEN_QUESTIONS = ROOT / "evals" / "policy_questions_unseen.json"
FRONT_MATTER = re.compile(r"\A\+\+\+\n(.*?)\n\+\+\+\n(.*)\Z", re.DOTALL)
HEADING = re.compile(r"^## ([A-Z]{3}-[0-9]+) (.+)$", re.MULTILINE)


class PolicyError(ValueError):
    """The corpus or its reference questions are inconsistent."""


class Limits(BaseModel, strict=True, frozen=True, extra="forbid"):
    """Numeric conditions stated in a section, in a form code can check."""

    first_reminder_after_days: int | None = None
    days_between_reminders: int | None = None
    max_reminders: int | None = None
    overdue_more_than_days: int | None = None
    needs_formal_notice: bool = False


class _Document(BaseModel, strict=True, frozen=True, extra="forbid"):
    document_id: str = Field(pattern=r"^[A-Z]{3}$")
    topic: str = Field(min_length=1)
    title: str = Field(min_length=1)
    version: int = Field(ge=1)
    effective_from: date
    effective_to: date | None = None
    parameters: dict[str, Limits] = {}


class Section(BaseModel, frozen=True):
    section_id: str
    version: int
    topic: str
    document_title: str
    heading: str
    text: str
    effective_from: date
    effective_to: date | None
    source: str
    limits: Limits = Limits()

    def applies_on(self, day: date) -> bool:
        """Both interval ends are inclusive."""
        return self.effective_from <= day and (
            self.effective_to is None or day <= self.effective_to
        )


class SectionRef(BaseModel, frozen=True, extra="forbid"):
    section_id: str
    version: int


class Question(BaseModel, frozen=True, extra="forbid"):
    id: str = Field(pattern=r"^[QU][0-9]{2,}$")
    question: str = Field(min_length=1)
    as_of: date
    expected: tuple[SectionRef, ...]
    no_answer_reason: str | None


def _parse(path: Path, source: str) -> list[Section]:
    match = FRONT_MATTER.match(path.read_text(encoding="utf-8"))
    if match is None:
        raise PolicyError(f"{source}: missing metadata block")
    try:
        document = _Document.model_validate(tomllib.loads(match[1]))
    except (tomllib.TOMLDecodeError, ValidationError) as exc:
        raise PolicyError(f"{source}: invalid metadata") from exc
    if document.effective_to and document.effective_to < document.effective_from:
        raise PolicyError(f"{source}: interval ends before it starts")
    # split() yields [preamble, id, heading, text, id, heading, text, ...]
    preamble, *parts = HEADING.split(match[2])
    if not parts:
        raise PolicyError(f"{source}: no sections")
    if preamble.strip():
        raise PolicyError(f"{source}: text outside a section")
    sections = []
    for section_id, heading, text in zip(
        parts[::3], parts[1::3], parts[2::3], strict=True
    ):
        if not section_id.startswith(f"{document.document_id}-"):
            raise PolicyError(f"{source}: {section_id} belongs to another document")
        if not text.strip():
            raise PolicyError(f"{source}: {section_id} is empty")
        sections.append(
            Section(
                section_id=section_id,
                version=document.version,
                topic=document.topic,
                document_title=document.title,
                heading=heading.strip(),
                text=text.strip(),
                effective_from=document.effective_from,
                effective_to=document.effective_to,
                source=source,
                limits=document.parameters.get(section_id, Limits()),
            )
        )
    unknown = set(document.parameters) - {s.section_id for s in sections}
    if unknown:
        raise PolicyError(f"{source}: parameters for missing {min(unknown)}")
    return sections


def _check_versions(sections: Iterable[Section]) -> None:
    by_id: defaultdict[str, list[Section]] = defaultdict(list)
    for section in sections:
        by_id[section.section_id].append(section)
    for section_id, versions in by_id.items():
        numbers = [section.version for section in versions]
        for number in numbers:
            if numbers.count(number) > 1:
                raise PolicyError(f"{section_id} repeats version {number}")
        ordered = sorted(versions, key=lambda section: section.effective_from)
        for earlier, later in pairwise(ordered):
            if earlier.applies_on(later.effective_from):
                raise PolicyError(f"{section_id} versions overlap")


def load_corpus(folder: Path = POLICY_DIR) -> list[Section]:
    """Every section of every version. Fails rather than returning a partial set."""
    sections = [
        section
        for path in sorted(folder.glob("*.md"))
        for section in _parse(path, f"{folder.name}/{path.name}")
    ]
    if not sections:
        raise PolicyError(f"No policies found in {folder.name}")
    _check_versions(sections)
    return sections


def in_effect(sections: Iterable[Section], day: date) -> dict[str, Section]:
    """The version of each section that applies on this day, keyed by section ID."""
    return {s.section_id: s for s in sections if s.applies_on(day)}


def load_questions(corpus: list[Section], path: Path = QUESTIONS) -> list[Question]:
    """Reference questions, checked against the rules in effect on their dates."""
    try:
        questions = [
            Question.model_validate(item)
            for item in json.loads(path.read_text(encoding="utf-8"))
        ]
    except (json.JSONDecodeError, ValidationError) as exc:
        raise PolicyError(f"{path.name}: invalid question") from exc
    if len({question.id for question in questions}) != len(questions):
        raise PolicyError(f"{path.name}: repeated question ID")
    for question in questions:
        current = in_effect(corpus, question.as_of)
        for ref in question.expected:
            section = current.get(ref.section_id)
            if section is None or section.version != ref.version:
                raise PolicyError(
                    f"{question.id}: {ref.section_id} v{ref.version} is not in effect"
                )
        if bool(question.expected) == bool(question.no_answer_reason):
            raise PolicyError(
                f"{question.id}: give expected sections or a no-answer reason"
            )
    return questions
