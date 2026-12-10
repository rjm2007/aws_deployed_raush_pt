"""
LLM seam for the SMS agent (Elliot by text).

  LLM.chat(*, model, messages, tools, timeout) -> {"content": str | None,
                                                  "tool_calls": [{"id", "name", "arguments": dict}],
                                                  "usage": {"prompt", "completion", "cached"}}  (usage: OpenAI only)
  reasoning_effort: SMS_AGENT_REASONING_EFFORT if set, else "none" for gpt-5.6* / gpt-6* with tools.

- OpenAILLM: plain `openai` lib (chat completions + function tools). Imported lazily, so the app starts
  without the package or a key.
- get_llm(): None when OPENAI_API_KEY is empty or `openai` is not installed (pipeline then holds the reply).
- FakeLLM(script): for tests / offline harness. Each step is a dict (as returned by chat) or a callable
  (messages, tools) -> dict, or an Exception instance to raise.

Messages use the OpenAI chat format (system / user / assistant with tool_calls / tool).
"""

from __future__ import annotations

import contextvars
import json
import os
from typing import Any, Callable, Protocol

from app.core.logger import logger


class LLMError(Exception):
    pass


class LLM(Protocol):
    async def chat(self, *, model: str, messages: list[dict], tools: list[dict] | None,
                   timeout: float) -> dict: ...


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def agent_model() -> str:
    return _env("SMS_AGENT_MODEL", "gpt-5.6-luna")


def summary_model() -> str:
    return _env("SMS_SUMMARY_MODEL", "gpt-5.6-luna")


# Models that reject function tools on Chat Completions unless reasoning_effort is "none" (400 otherwise ->
# every reply would be the fallback text). Found in real-model tests, Dec 10 2026.
_NONE_EFFORT_PREFIXES = ("gpt-5.6", "gpt-6")


def reasoning_effort_for(model: str, has_tools: bool, env_value: str | None = None) -> str | None:
    """reasoning_effort to send: SMS_AGENT_REASONING_EFFORT wins when set; else "none" for gpt-5.6* / gpt-6*
    models when tools are sent; else None (= the model's default, field not sent)."""
    env_value = (env_value if env_value is not None else _env("SMS_AGENT_REASONING_EFFORT")).strip()
    if env_value:
        return env_value
    if has_tools and str(model or "").strip().lower().startswith(_NONE_EFFORT_PREFIXES):
        return "none"
    return None


def _usage(resp) -> dict:
    """Token counts from a chat-completions response (0 when missing)."""
    u = getattr(resp, "usage", None)
    if u is None:
        return {"prompt": 0, "completion": 0, "cached": 0}
    det = getattr(u, "prompt_tokens_details", None)
    return {"prompt": int(getattr(u, "prompt_tokens", 0) or 0),
            "completion": int(getattr(u, "completion_tokens", 0) or 0),
            "cached": int(getattr(det, "cached_tokens", 0) or 0) if det is not None else 0}


class OpenAILLM:
    """Async OpenAI chat-completions client. One instance per process is enough."""

    def __init__(self, api_key: str):
        import openai  # lazy: the package is optional until the client key exists
        self._client = openai.AsyncOpenAI(api_key=api_key, max_retries=0)
        self._effort = _env("SMS_AGENT_REASONING_EFFORT")   # e.g. "low"; empty = auto (reasoning_effort_for)

    async def chat(self, *, model: str, messages: list[dict], tools: list[dict] | None,
                   timeout: float) -> dict:
        kw: dict[str, Any] = {"model": model, "messages": messages, "timeout": timeout}
        if tools:
            kw["tools"] = tools
            kw["parallel_tool_calls"] = False          # prompt rule: one tool at a time
        effort = EFFORT_OVERRIDE.get() or reasoning_effort_for(model, bool(tools), self._effort)
        if effort:
            kw["reasoning_effort"] = effort
        try:
            resp = await self._client.chat.completions.create(**kw)
        except Exception as e:  # network, auth, rate limit, bad model ... -> one error type for the agent
            raise LLMError(f"{type(e).__name__}") from e
        msg = resp.choices[0].message
        calls = []
        for tc in msg.tool_calls or []:
            raw = getattr(tc.function, "arguments", None) or "{}"
            try:
                args = json.loads(raw) if isinstance(raw, str) else dict(raw)
            except (ValueError, TypeError):
                args = {}
            calls.append({"id": tc.id, "name": tc.function.name, "arguments": args if isinstance(args, dict) else {}})
        return {"content": msg.content, "tool_calls": calls, "usage": _usage(resp)}


_CACHED: dict[str, Any] = {}
# set only around the self-harm classifier call (safety.classify): "none" = fastest answer, no reasoning
EFFORT_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar("sms_effort_override", default=None)


def get_llm() -> LLM | None:
    """The real client, or None when there is no key / no openai package (never raises)."""
    key = _env("OPENAI_API_KEY")
    if not key:
        return None
    if _CACHED.get("key") == key:
        return _CACHED["llm"]
    try:
        llm = OpenAILLM(key)
    except Exception as e:   # ImportError when openai is not installed
        logger.warning("sms_agent: OpenAI client unavailable (%s) — agent off", type(e).__name__)
        return None
    _CACHED.update(key=key, llm=llm)
    return llm


# the original getter (sims patch get_llm with a FakeLLM; the safety classifier must never eat those scripts)
_REAL_GET_LLM = get_llm


Step = dict | Callable[[list[dict], list[dict] | None], dict] | BaseException


class FakeLLM:
    """Scripted LLM. Records every call (model, messages copy, tool names) in .calls."""

    def __init__(self, script: list[Step] | None = None, default: dict | None = None):
        self.script = list(script or [])
        self.default = default
        self.calls: list[dict] = []

    async def chat(self, *, model: str, messages: list[dict], tools: list[dict] | None,
                   timeout: float) -> dict:
        self.calls.append({"model": model, "messages": [dict(m) for m in messages],
                           "tools": [t["function"]["name"] for t in tools or []], "timeout": timeout})
        if not self.script:
            if self.default is None:
                raise LLMError("FakeLLM script exhausted")
            step: Step = json.loads(json.dumps(self.default))   # fresh copy each call
        else:
            step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            step = step(messages, tools)
            if hasattr(step, "__await__"):        # async step (sims: e.g. a text arriving mid-run)
                step = await step
        out = {"content": step.get("content"), "tool_calls": list(step.get("tool_calls") or [])}
        for i, tc in enumerate(out["tool_calls"]):
            tc.setdefault("id", f"fake-{len(self.calls)}-{i}")
            tc.setdefault("arguments", {})
        return out


def say(text: str) -> dict:
    """FakeLLM step: a final text reply."""
    return {"content": text, "tool_calls": []}


def call(tool: str, /, **arguments) -> dict:
    """FakeLLM step: one tool call."""
    return {"content": None, "tool_calls": [{"name": tool, "arguments": arguments}]}
