"""Model adapter: structured replies, usage and failures. No network."""

import json
from collections.abc import Callable
from typing import Literal

import httpx2 as http
import pytest
from pydantic import BaseModel

import llm


class Choice(BaseModel):
    color: Literal["red", "blue"]


def reply(content: str) -> http.Response:
    body = {
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 40, "completion_tokens": 7},
    }
    return http.Response(200, json=body)


def model(handle: Callable[[http.Request], http.Response]) -> llm.HttpModel:
    return llm.HttpModel(
        base_url="http://llm.test/v1",
        model="demo-model",
        api_key="secret-key-123",
        transport=http.MockTransport(handle),
    )


def ask(target: llm.HttpModel) -> llm.Reply[Choice]:
    return target.complete(system="Pick a color.", user="Sky?", schema=Choice)


def test_reply_is_validated_and_usage_is_counted() -> None:
    seen: list[http.Request] = []

    def handle(request: http.Request) -> http.Response:
        seen.append(request)
        return reply('{"color": "blue"}')

    answer = ask(model(handle))
    assert answer.value.color == "blue"
    assert (answer.input_tokens, answer.output_tokens) == (40, 7)
    [request] = seen
    sent = json.loads(request.content)
    assert str(request.url) == "http://llm.test/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer secret-key-123"
    assert (sent["model"], sent["temperature"]) == ("demo-model", 0)
    schema = sent["response_format"]["json_schema"]["schema"]
    assert schema["properties"]["color"]["enum"] == ["red", "blue"]


def test_invalid_reply_is_retried_once_and_tokens_add_up() -> None:
    replies = iter([reply('{"color": "green"}'), reply('{"color": "red"}')])
    answer = ask(model(lambda _: next(replies)))
    assert answer.value.color == "red"
    assert answer.input_tokens == 80


def test_repeated_invalid_replies_fail() -> None:
    calls = 0

    def handle(request: http.Request) -> http.Response:
        nonlocal calls
        calls += 1
        return reply("I think blue is nice")

    with pytest.raises(llm.ModelError, match="did not follow"):
        ask(model(handle))
    assert calls == 2


@pytest.mark.parametrize("status", [401, 429, 500])
def test_http_errors_never_include_the_key_or_the_body(status: int) -> None:
    body = {"error": "bad key secret-key-123"}
    with pytest.raises(llm.ModelError, match=f"HTTP {status}") as caught:
        ask(model(lambda _: http.Response(status, json=body)))
    assert "secret-key-123" not in str(caught.value)


def test_unreachable_model_is_reported() -> None:
    def down(request: http.Request) -> http.Response:
        raise http.ConnectError("refused", request=request)

    with pytest.raises(llm.ModelError, match="unavailable"):
        ask(model(down))


def test_missing_configuration_explains_what_to_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(llm, "load_dotenv", lambda path: False)
    for name in ("FINOPS_LLM_BASE_URL", "FINOPS_LLM_MODEL", "FINOPS_LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(llm.ModelError, match="FINOPS_LLM_BASE_URL"):
        llm.from_env()


def test_key_is_not_sent_over_plain_http_to_another_machine() -> None:
    with pytest.raises(llm.ModelError, match="https"):
        llm.HttpModel(base_url="http://example.com/v1", model="m", api_key="k")
    llm.HttpModel(base_url="http://127.0.0.1:8080/v1", model="m", api_key="")
