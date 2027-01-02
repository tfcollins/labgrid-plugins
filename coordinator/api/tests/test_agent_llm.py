"""Tests for the OpenAI-compatible chat client the agent uses."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from app.agent.llm import LLMClient, LLMError

URL = "http://model.mock/v1"
CHAT = f"{URL}/chat/completions"


def _reply(message: dict, usage: dict | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            "usage": usage or {"prompt_tokens": 11, "completion_tokens": 7},
        },
    )


def test_unconfigured_without_a_url():
    assert not LLMClient(url=None, model="m").is_configured
    assert LLMClient(url=URL, model="m").is_configured


@pytest.mark.asyncio
@respx.mock
async def test_text_reply_and_usage():
    route = respx.post(CHAT).mock(
        return_value=_reply({"role": "assistant", "content": "All clean."})
    )
    client = LLMClient(url=URL + "/", model="qwen")
    reply = await client.chat([{"role": "user", "content": "hi"}])
    await client.close()

    assert reply.content == "All clean."
    assert reply.tool_calls == []
    assert (reply.prompt_tokens, reply.completion_tokens) == (11, 7)
    sent = json.loads(route.calls[0].request.content)
    assert sent["model"] == "qwen"
    assert sent["messages"] == [{"role": "user", "content": "hi"}]
    assert "tools" not in sent


@pytest.mark.asyncio
@respx.mock
async def test_tool_calls_are_parsed_and_tools_are_sent():
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": "get_place", "arguments": '{"name": "tron"}'},
            }
        ],
    }
    route = respx.post(CHAT).mock(return_value=_reply(message))
    tools = [{"type": "function", "function": {"name": "get_place", "parameters": {}}}]
    client = LLMClient(url=URL, model="qwen")
    reply = await client.chat([{"role": "user", "content": "hi"}], tools=tools)
    await client.close()

    assert reply.content is None
    assert len(reply.tool_calls) == 1
    call = reply.tool_calls[0]
    assert (call.id, call.name, call.arguments, call.error) == (
        "call-1",
        "get_place",
        {"name": "tron"},
        None,
    )
    sent = json.loads(route.calls[0].request.content)
    assert sent["tools"] == tools
    assert sent["tool_choice"] == "auto"
    # What goes back into the conversation is the assistant turn as the model wrote it.
    assert reply.message["tool_calls"][0]["id"] == "call-1"


@pytest.mark.asyncio
@respx.mock
async def test_unparseable_arguments_are_reported_on_the_call_not_raised():
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "c", "type": "function", "function": {"name": "x", "arguments": "{oops"}},
            {"id": "d", "type": "function", "function": {"name": "y", "arguments": "[1]"}},
        ],
    }
    respx.post(CHAT).mock(return_value=_reply(message))
    client = LLMClient(url=URL, model="qwen")
    reply = await client.chat([{"role": "user", "content": "hi"}])
    await client.close()

    assert reply.tool_calls[0].arguments == {}
    assert "not valid JSON" in reply.tool_calls[0].error
    assert "JSON object" in reply.tool_calls[1].error


@pytest.mark.asyncio
@respx.mock
async def test_api_key_is_sent_as_a_bearer_token():
    route = respx.post(CHAT).mock(return_value=_reply({"role": "assistant", "content": "ok"}))
    client = LLMClient(url=URL, model="qwen", api_key="s3cret")
    await client.chat([{"role": "user", "content": "hi"}])
    await client.close()
    assert route.calls[0].request.headers["Authorization"] == "Bearer s3cret"


@pytest.mark.asyncio
@respx.mock
async def test_one_retry_when_the_model_cannot_be_reached():
    route = respx.post(CHAT).mock(
        side_effect=[
            httpx.ConnectError("refused"),
            _reply({"role": "assistant", "content": "ok"}),
        ]
    )
    client = LLMClient(url=URL, model="qwen", retry_delay=0)
    reply = await client.chat([{"role": "user", "content": "hi"}])
    await client.close()
    assert reply.content == "ok"
    assert route.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_unreachable_model_raises_a_plain_error():
    respx.post(CHAT).mock(side_effect=httpx.ConnectError("refused"))
    client = LLMClient(url=URL, model="qwen", retry_delay=0)
    with pytest.raises(LLMError, match="cannot reach the model"):
        await client.chat([{"role": "user", "content": "hi"}])
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_http_error_is_not_retried_and_names_the_status():
    route = respx.post(CHAT).mock(return_value=httpx.Response(500, text="boom"))
    client = LLMClient(url=URL, model="qwen", retry_delay=0)
    with pytest.raises(LLMError, match="HTTP 500"):
        await client.chat([{"role": "user", "content": "hi"}])
    await client.close()
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_timeout_and_malformed_body_raise_llm_error():
    respx.post(CHAT).mock(side_effect=httpx.ReadTimeout("slow"))
    client = LLMClient(url=URL, model="qwen", retry_delay=0)
    with pytest.raises(LLMError, match="did not answer"):
        await client.chat([{"role": "user", "content": "hi"}])

    respx.post(CHAT).mock(return_value=httpx.Response(200, json={"choices": []}))
    with pytest.raises(LLMError, match="unexpected"):
        await client.chat([{"role": "user", "content": "hi"}])
    await client.close()


@pytest.mark.asyncio
async def test_chat_without_a_url_raises():
    with pytest.raises(LLMError, match="not configured"):
        await LLMClient(url=None, model="m").chat([{"role": "user", "content": "hi"}])
