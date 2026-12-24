"""Connect the assistant to real evidence: MCP tools and the policy index."""

import re
from collections.abc import Callable, Sequence
from datetime import date
from typing import Any

import anyio
import httpx2 as http
import sqlalchemy as sa
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy.exc import SQLAlchemyError

from assistant import ToolRefused, ToolUnavailable
from policy_corpus import in_effect, load_corpus
from policy_index import Embedder
from policy_search import IndexNotReady, search

# The baseline showed the right rule in the top five every time, while the
# similarity cutoff discarded some. The model reads all five and decides.
POLICY_CANDIDATES = 5
_PREFIX = re.compile(r"^Error executing tool \w+: ")


class McpTools:
    """Calls the MCP server with an agent token, like any outside client would."""

    def __init__(self, url: str, token: str, timeout: float = 15.0) -> None:
        self._url = url
        self._headers = {"Authorization": f"Bearer {token}"}
        self._timeout = timeout

    def call(self, name: str, arguments: dict[str, str]) -> dict[str, Any]:
        async def go() -> Any:
            async with (
                http.AsyncClient(
                    headers=self._headers, timeout=self._timeout, trust_env=False
                ) as web,
                Client(streamable_http_client(self._url, http_client=web)) as client,
            ):
                return await client.call_tool(name, arguments)

        try:
            result = anyio.run(go)
        # The client may raise a group of transport errors. None of them says
        # anything about the records, so all mean the same: no answer.
        except Exception as exc:
            raise ToolUnavailable("the records service did not answer") from exc
        if result.is_error:
            text = " ".join(getattr(part, "text", "") for part in result.content)
            raise ToolRefused(_PREFIX.sub("", text))
        return dict(result.structured_content or {})


class IndexedPolicies:
    def __init__(self, engine: sa.Engine, embedder: Callable[[], Embedder]) -> None:
        self._engine = engine
        self._load = embedder
        self._embedder: Embedder | None = None

    def find(
        self, question: str, as_of: date, required: Sequence[str]
    ) -> list[dict[str, Any]]:
        """The closest sections in effect. They may not answer the question."""
        current = in_effect(load_corpus(), as_of)
        try:
            self._embedder = self._embedder or self._load()
            result = search(
                self._engine,
                self._embedder,
                question,
                as_of,
                cutoff=-1,
                limit=POLICY_CANDIDATES,
            )
        except (IndexNotReady, SQLAlchemyError, OSError) as exc:
            raise ToolUnavailable("the policy index did not answer") from exc
        found = [item.section_id for item in result.evidence]
        wanted = dict.fromkeys([*found, *required])
        return [
            {
                "section_id": section.section_id,
                "version": section.version,
                "heading": section.heading,
                "text": section.text,
                "source": section.source,
                "effective_from": section.effective_from.isoformat(),
                "limits": section.limits.model_dump(exclude_defaults=True),
            }
            for section_id in wanted
            if (section := current.get(section_id))
        ]
