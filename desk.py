"""One analyst working with the assistant: ask, decide and continue later.

The assistant borrows the person's access, so it never sees more than they may.
Sessions are saved in PostgreSQL and survive a restart. Decisions use the person's
own token and never pass through the assistant.
"""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime
from typing import Any, Self

import sqlalchemy as sa
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import Connection
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

import access
from access import Principal
from approvals import ActionService
from assistant import Assistant, Turn
from connectors import IndexedPolicies, McpTools
from invoice_case import local_date
from llm import Model
from policy_index import Embedder, LocalEmbedder


@contextmanager
def checkpoints(engine: sa.Engine) -> Iterator[PostgresSaver]:
    """Saved sessions, in the same schema as this engine."""
    with engine.connect() as conn:
        schema = conn.scalar(sa.text("SELECT current_schema()"))
    address = engine.url.set(drivername="postgresql")
    pool: ConnectionPool[Connection[dict[str, Any]]] = ConnectionPool(
        address.render_as_string(hide_password=False),
        min_size=1,
        max_size=4,
        open=False,
        kwargs={
            "autocommit": True,
            "row_factory": dict_row,
            "connect_timeout": 5,
            "options": f"-csearch_path={schema}",
        },
    )
    with pool:
        saver = PostgresSaver(pool)
        saver.setup()
        yield saver


class Desk:
    def __init__(
        self,
        engine: sa.Engine,
        person: Principal,
        *,
        model: Model,
        mcp_url: str,
        clock: Callable[[], datetime],
        embedder: Callable[[], Embedder] = LocalEmbedder,
    ) -> None:
        self._engine = engine
        self._person = person
        self._model = model
        self._mcp_url = mcp_url
        self._clock = clock
        self._embedder = embedder
        self._cleanup = ExitStack()

    def __enter__(self) -> Self:
        borrowed = access.delegate(self._engine, self._person, self._clock())
        loan = access.verify(self._engine, borrowed, self._clock())
        assert loan is not None
        self._cleanup.callback(
            lambda: access.revoke(self._engine, loan.token_id, self._clock())
        )
        self._saver = self._cleanup.enter_context(checkpoints(self._engine))
        self._assistant = Assistant(
            self._model,
            McpTools(self._mcp_url, borrowed),
            IndexedPolicies(self._engine, self._embedder),
            today=lambda: local_date(self._clock()),
            checkpointer=self._saver,
        )
        return self

    def __exit__(self, *error: object) -> None:
        self._cleanup.close()

    def _key(self, session: str) -> str:
        """Sessions belong to a person, so two people can use the same name."""
        return f"{self._person.name}/{session}"

    def ask(self, session: str, question: str) -> Turn:
        return self._assistant.ask(self._key(session), question)

    def current(self, session: str) -> Turn:
        return self._assistant.current(self._key(session))

    def resume(self, session: str) -> Turn:
        return self._assistant.resume(self._key(session))

    def decide(self, session: str, *, approve: bool) -> Turn:
        """Record this person's decision, then let the assistant continue."""
        turn = self.current(session)
        if turn.kind != "awaiting_approval" or turn.request is None:
            raise LookupError("Nothing is waiting for a decision in this session")
        ActionService(self._engine, self._person, self._clock).decide(
            turn.request["request_id"], approve=approve
        )
        return self.resume(session)

    def forget(self, session: str) -> None:
        """Delete the saved questions and evidence of a session."""
        self._saver.delete_thread(self._key(session))
