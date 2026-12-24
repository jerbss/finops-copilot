"""Deterministic embedding models for tests. No download, no network."""

import hashlib
import math
import re
from collections.abc import Mapping, Sequence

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
