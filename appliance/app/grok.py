"""Opt-in Grok answering; business decisions stay in Floodman's call controller."""
from __future__ import annotations

import asyncio
from contextlib import aclosing
import json
import logging
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx

from app.call_diagnostics import emit_current
from app.config import Settings
from app.llm import LocalLLM
from app.tel_agent_runtime import TelAgentLLM

logger = logging.getLogger(__name__)
BASE_URL = "https://api.grok.com/v1"


class GrokLLM(TelAgentLLM):
    """Use the existing answering/wording contracts without external tools."""

    def __init__(self, settings: Settings):
        # Reuse Tel-Agent's wording contract, without loading its provider SDK
        # or selecting an unrelated retained Groq credential.
        LocalLLM.__init__(self, settings)
        if settings.local_ai_only or not settings.xai_api_key:
            raise ValueError("Grok requires LOCAL_AI_ONLY=false and XAI_API_KEY")
        self.remote_healthy = False

    @property
    def provider_name(self) -> str:
        return "xai-grok"

    @property
    def model_name(self) -> str:
        return self.settings.xai_model

    def _payload(self, messages: list[dict[str, str]], *, max_tokens: int,
                 temperature: float, stream: bool, json_schema: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model_name,
            "messages": messages,
            "reasoning_effort": self.settings.xai_reasoning_effort,
            "max_completion_tokens": max(16, min(1024, int(max_tokens))),
            "temperature": max(0.0, min(2.0, float(temperature))),
            "stream": stream,
            "store": False,
        }
        if json_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "floodman_answer", "strict": True, "schema": json_schema},
            }
        return payload

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.settings.xai_api_key}"}

    def _failure(self, exc: Exception, *, partial: bool = False) -> None:
        # Never log provider bodies, prompts, credentials, or caller details.
        emit_current("llm_stream_partial" if partial else "llm_fallback", level="warning",
                     reason="xai_answer", error_type=type(exc).__name__)
        logger.warning("Grok answer unavailable: %s", type(exc).__name__)

    async def health(self) -> bool:
        self.remote_healthy = False
        try:
            async with asyncio.timeout(2.0):
                async with httpx.AsyncClient(timeout=2.0, trust_env=False, follow_redirects=False) as client:
                    response = await client.get(BASE_URL + "/models", headers=self._headers)
                    response.raise_for_status()
                    models = response.json().get("data", [])
                    if isinstance(models, list) and any(isinstance(item, dict) and item.get("id") == self.model_name
                                                        for item in models):
                        self.remote_healthy = True
                        return True
        except (httpx.HTTPError, ValueError, AttributeError, TimeoutError):
            pass
        return await LocalLLM.health(self) if self.settings.xai_local_fallback else False

    @staticmethod
    def _content(data: Any) -> str:
        try:
            choice = data["choices"][0]
            message = choice["message"]
            if not isinstance(choice, dict) or not isinstance(message, dict):
                raise ValueError("Invalid Grok answer")
        except (KeyError, IndexError, TypeError):
            raise ValueError("Invalid Grok answer") from None
        if choice.get("finish_reason") != "stop" or message.get("refusal") or message.get("tool_calls"):
            raise ValueError("Incomplete Grok answer")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Empty Grok answer")
        return content.strip()

    async def _chat(self, messages: list[dict[str, str]], *, max_tokens: int = 180,
                    temperature: float = 0.1, json_schema: dict[str, Any] | None = None,
                    timeout_seconds: float | None = None) -> str:
        budget = self.settings.xai_timeout_seconds
        if timeout_seconds is not None:
            budget = min(budget, timeout_seconds)
        # The total budget includes any explicitly enabled local recovery.
        async with asyncio.timeout(budget):
            try:
                async with httpx.AsyncClient(timeout=budget, trust_env=False, follow_redirects=False) as client:
                    response = await client.post(BASE_URL + "/chat/completions", headers=self._headers,
                        json=self._payload(messages, max_tokens=max_tokens, temperature=temperature,
                                           stream=False, json_schema=json_schema))
                    response.raise_for_status()
                    return self._content(response.json())
            except Exception as exc:
                self._failure(exc)
                if not self.settings.xai_local_fallback:
                    raise ValueError("Grok answer unavailable") from None
                try:
                    return await LocalLLM._chat(self, messages, max_tokens=max_tokens, temperature=temperature,
                                                json_schema=json_schema, timeout_seconds=budget)
                except Exception as local_exc:
                    self._failure(local_exc)
                    raise ValueError("Grok recovery unavailable") from None

    async def stream_text(self, messages: list[dict[str, str]], *, max_tokens: int = 180,
                          temperature: float = 0.1) -> AsyncIterator[str]:
        emitted = False
        finished = False
        async with asyncio.timeout(self.settings.xai_timeout_seconds):
            try:
                async with httpx.AsyncClient(timeout=self.settings.xai_timeout_seconds,
                                              trust_env=False, follow_redirects=False) as client:
                    async with client.stream("POST", BASE_URL + "/chat/completions", headers=self._headers,
                            json=self._payload(messages, max_tokens=max_tokens, temperature=temperature,
                                               stream=True)) as response:
                        response.raise_for_status()
                        async for line in response.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            raw = line[5:].strip()
                            if raw == "[DONE]":
                                if not emitted or not finished:
                                    raise ValueError("Incomplete Grok stream")
                                return
                            data = json.loads(raw)
                            if "error" in data:
                                raise ValueError("Grok stream error")
                            for choice in data.get("choices", []):
                                delta = choice.get("delta") or {}
                                reason = choice.get("finish_reason")
                                if delta.get("refusal") or delta.get("tool_calls") or reason not in {None, "stop"}:
                                    raise ValueError("Incomplete Grok stream")
                                content = delta.get("content")
                                if content is not None and not isinstance(content, str):
                                    raise ValueError("Invalid Grok stream content")
                                if content:
                                    if finished:
                                        raise ValueError("Content after completed Grok stream")
                                    emitted = True
                                    yield content
                                if reason == "stop":
                                    finished = True
                        raise ValueError("Unfinished Grok stream")
            except Exception as exc:
                self._failure(exc, partial=emitted)
                # A partial rewrite must fail as a whole. The phone driver then
                # speaks the complete required response instead of half a turn.
                if emitted or not self.settings.xai_local_fallback:
                    raise ValueError("Grok stream unavailable") from None
                try:
                    answer = await LocalLLM._chat(self, messages, max_tokens=max_tokens, temperature=temperature,
                                                  timeout_seconds=self.settings.xai_timeout_seconds)
                except Exception as local_exc:
                    self._failure(local_exc)
                    raise ValueError("Grok recovery unavailable") from None
                if answer:
                    yield answer

    async def stream_spoken_reply(self, *, caller_text: str, required_reply: str, state: dict[str, Any],
                                 history: Sequence[dict[str, str]]) -> AsyncIterator[str]:
        bounded = [{"role": item["role"], "content": str(item.get("content") or "")[:800]}
                   for item in history[-12:] if item.get("role") in {"user", "assistant"}]
        async with aclosing(super().stream_spoken_reply(caller_text=caller_text[:1000], required_reply=required_reply[:1500],
                state={"stage": str(state.get("stage") or "")[:80]}, history=bounded)) as stream:
            async for piece in stream:
                yield piece
