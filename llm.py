"""Talk to any model with an OpenAI-compatible API, hosted or on this machine.

Settings, in the environment or the ignored .env file:
  FINOPS_LLM_BASE_URL  for example http://127.0.0.1:8080/v1
  FINOPS_LLM_MODEL     the model name the server expects
  FINOPS_LLM_API_KEY   leave empty for a local server
"""

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import httpx2 as http
from dotenv import load_dotenv
from pydantic import BaseModel, ValidationError

ATTEMPTS = 2
MAX_OUTPUT_TOKENS = 900


class ModelError(RuntimeError):
    """The model gave no usable reply. The message is safe to show."""


@dataclass(frozen=True)
class Reply[T: BaseModel]:
    value: T
    input_tokens: int
    output_tokens: int
    seconds: float


class Model(Protocol):
    @property
    def name(self) -> str: ...

    def complete[T: BaseModel](
        self, *, system: str, user: str, schema: type[T]
    ) -> Reply[T]: ...


class _Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0


class _Message(BaseModel):
    content: str


class _Choice(BaseModel):
    message: _Message


class _Completion(BaseModel):
    choices: list[_Choice]
    usage: _Usage = _Usage()


class HttpModel:
    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str,
        timeout: float = 120.0,
        transport: http.BaseTransport | None = None,
    ) -> None:
        address = urlsplit(base_url)
        local = address.hostname in {"127.0.0.1", "localhost", "::1"}
        if api_key and address.scheme != "https" and not local and transport is None:
            raise ModelError("Use an https address to send an API key")
        self.name = model
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._http = http.Client(
            headers=headers, timeout=timeout, transport=transport, trust_env=not local
        )
        self._url = base_url.rstrip("/") + "/chat/completions"

    def complete[T: BaseModel](
        self, *, system: str, user: str, schema: type[T]
    ) -> Reply[T]:
        """Ask for JSON that follows the schema, and check that it does."""
        request = {
            "model": self.name,
            "temperature": 0,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema.__name__,
                    "schema": schema.model_json_schema(),
                },
            },
        }
        started = time.monotonic()
        used = _Usage()
        for _ in range(ATTEMPTS):
            completion = self._send(request)
            used.prompt_tokens += completion.usage.prompt_tokens
            used.completion_tokens += completion.usage.completion_tokens
            try:
                value = schema.model_validate_json(
                    completion.choices[0].message.content
                )
            except (ValidationError, IndexError):
                continue
            return Reply(
                value,
                used.prompt_tokens,
                used.completion_tokens,
                time.monotonic() - started,
            )
        raise ModelError("The model did not follow the requested format")

    def _send(self, request: dict[str, object]) -> _Completion:
        try:
            response = self._http.post(self._url, json=request)
        except http.TimeoutException as exc:
            raise ModelError("The model took too long to answer") from exc
        except http.RequestError as exc:
            raise ModelError("The model is unavailable") from exc
        if response.status_code != 200:
            raise ModelError(f"The model returned HTTP {response.status_code}")
        try:
            return _Completion.model_validate_json(response.content)
        except ValidationError as exc:
            raise ModelError("The model returned an unexpected reply") from exc


def from_env() -> HttpModel:
    load_dotenv(Path(__file__).with_name(".env"))
    base_url = os.getenv("FINOPS_LLM_BASE_URL", "")
    model = os.getenv("FINOPS_LLM_MODEL", "")
    if not base_url or not model:
        raise ModelError("Set FINOPS_LLM_BASE_URL and FINOPS_LLM_MODEL in .env")
    return HttpModel(
        base_url=base_url, model=model, api_key=os.getenv("FINOPS_LLM_API_KEY", "")
    )
