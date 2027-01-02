"""Chat client for an OpenAI-compatible endpoint (a local vLLM, Ollama, llama.cpp...)."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class LLMError(Exception):
    """The model could not be asked, or its answer could not be used."""


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    # Set when the model's arguments were not a JSON object; the call is answered
    # with this text instead of being run.
    error: str | None = None


@dataclass(frozen=True)
class LLMReply:
    content: str | None
    tool_calls: list[ToolCall]
    # The assistant turn to append to the conversation before the tool answers.
    message: dict[str, Any]
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning: str | None = field(default=None, compare=False)


def _parse_call(raw: dict) -> ToolCall:
    function = raw.get("function") or {}
    name = str(function.get("name") or "")
    call_id = str(raw.get("id") or name)
    text = function.get("arguments")
    if text in (None, ""):
        return ToolCall(id=call_id, name=name, arguments={})
    if isinstance(text, dict):
        return ToolCall(id=call_id, name=name, arguments=text)
    try:
        parsed = json.loads(text)
    except ValueError as e:
        return ToolCall(
            id=call_id, name=name, arguments={}, error=f"arguments are not valid JSON: {e}"
        )
    if not isinstance(parsed, dict):
        return ToolCall(
            id=call_id, name=name, arguments={}, error="arguments must be a JSON object"
        )
    return ToolCall(id=call_id, name=name, arguments=parsed)


class LLMClient:
    def __init__(
        self,
        url: str | None,
        model: str | None,
        *,
        api_key: str | None = None,
        timeout: float = 120.0,
        retry_delay: float = 2.0,
    ):
        self.url = url.rstrip("/") if url else None
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.retry_delay = retry_delay
        self._client: httpx.AsyncClient | None = None

    @property
    def is_configured(self) -> bool:
        return bool(self.url and self.model)

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            headers = {"Accept": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            self._client = httpx.AsyncClient(
                headers=headers,
                timeout=httpx.Timeout(self.timeout, connect=10.0),
            )
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def _post(self, body: dict) -> httpx.Response:
        client = self._get_client()
        url = f"{self.url}/chat/completions"
        try:
            return await client.post(url, json=body)
        except httpx.ConnectError:
            # A model server that is restarting refuses connections for a moment.
            await asyncio.sleep(self.retry_delay)
            return await client.post(url, json=body)

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMReply:
        if not self.is_configured:
            raise LLMError("the agent's model is not configured")
        body: dict[str, Any] = {"model": self.model, "messages": messages, "temperature": 0.2}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        try:
            response = await self._post(body)
        except httpx.TimeoutException as e:
            raise LLMError(f"the model did not answer within {self.timeout:.0f}s") from e
        except httpx.TransportError as e:
            raise LLMError(f"cannot reach the model at {self.url}: {e}") from e
        if response.status_code >= 400:
            raise LLMError(f"the model returned HTTP {response.status_code}: {response.text[:300]}")
        try:
            data = response.json()
            message = data["choices"][0]["message"]
            usage = data.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise LLMError(f"unexpected answer from the model: {type(e).__name__}") from e

        calls = [_parse_call(c) for c in (message.get("tool_calls") or [])]
        turn: dict[str, Any] = {"role": "assistant", "content": message.get("content")}
        if calls:
            turn["tool_calls"] = message["tool_calls"]
        return LLMReply(
            content=message.get("content"),
            tool_calls=calls,
            message=turn,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            reasoning=message.get("reasoning") or message.get("reasoning_content"),
        )
