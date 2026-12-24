"""Deterministic stand-ins for models. No download, no network."""

import hashlib
import math
import re
from collections.abc import Mapping, Sequence

from pydantic import BaseModel

from explain import Draft
from llm import Reply
from policy_index import DIMENSIONS


class WordEmbedder:
    """Shared words give similar vectors."""

    def __init__(self, model: str = "test-words") -> None:
        self.model = model
        self.embedded: list[str] = []

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * DIMENSIONS
        for word in re.findall(r"[a-z]+", text.lower()):
            digest = hashlib.sha256(word.encode()).digest()
            vector[int.from_bytes(digest[:4]) % DIMENSIONS] += 1.0
        return vector

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.embedded += texts
        return [self._vector(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


class AngleEmbedder:
    """Places each text at a chosen angle, so similarity is exactly its cosine."""

    model = "test-angles"

    def __init__(self, degrees: Mapping[str, float]) -> None:
        self.degrees = degrees

    def embed_query(self, text: str) -> list[float]:
        [angle] = [a for key, a in self.degrees.items() if key in text]
        radians = math.radians(angle)
        return [math.cos(radians), math.sin(radians)] + [0.0] * (DIMENSIONS - 2)

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self.embed_query(text) for text in texts]


class ScriptedModel:
    """Returns the plan written for a question, then one fixed draft.

    Without a draft, asking for an explanation fails the test. That proves the
    facts alone settled the answer.
    """

    name = "scripted"

    def __init__(
        self, plans: Mapping[str, BaseModel], draft: BaseModel | None = None
    ) -> None:
        self.plans = plans
        self.draft = draft
        self.prompts: list[str] = []

    def complete[T: BaseModel](
        self, *, system: str, user: str, schema: type[T]
    ) -> Reply[T]:
        self.prompts.append(user)
        if schema is Draft:
            assert self.draft is not None, "The model was asked to explain"
            found = self.draft
        else:
            [found] = [plan for text, plan in self.plans.items() if text in user]
        value = schema.model_validate(found.model_dump())
        return Reply(value, input_tokens=10, output_tokens=5, seconds=0.0)
