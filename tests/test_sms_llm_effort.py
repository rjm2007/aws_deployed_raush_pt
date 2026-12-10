"""SMS agent LLM seam: reasoning_effort default ("none" for gpt-5.6* / gpt-6* with tools) + token usage."""

import asyncio
from types import SimpleNamespace

import pytest

from app.sms_agent import llm as llm_mod
from app.sms_agent.llm import reasoning_effort_for


@pytest.mark.parametrize("model,tools,env,want", [
    ("gpt-5.6-luna", True, "", "none"),
    ("gpt-5.6-terra", True, "", "none"),
    ("gpt-6.1-terra", True, "", "none"),
    ("gpt-6-luna", True, "", "none"),
    ("GPT-6-Luna", True, "", "none"),
    ("gpt-5.6-luna", False, "", None),        # summary call (no tools): model default
    ("gpt-4.1-mini", True, "", None),          # other families: model default
    ("gpt-5.6-luna", True, "low", "low"),      # env always wins
    ("gpt-4.1-mini", True, "medium", "medium"),
])
def test_reasoning_effort_for(model, tools, env, want):
    assert reasoning_effort_for(model, tools, env) == want


def test_reasoning_effort_reads_env(monkeypatch):
    monkeypatch.delenv("SMS_AGENT_REASONING_EFFORT", raising=False)
    assert reasoning_effort_for("gpt-5.6-luna", True) == "none"
    monkeypatch.setenv("SMS_AGENT_REASONING_EFFORT", "minimal")
    assert reasoning_effort_for("gpt-5.6-luna", True) == "minimal"


class _FakeCompletions:
    def __init__(self):
        self.kw = []

    async def create(self, **kw):
        self.kw.append(kw)
        msg = SimpleNamespace(content="hi", tool_calls=None)
        usage = SimpleNamespace(prompt_tokens=100, completion_tokens=7,
                                prompt_tokens_details=SimpleNamespace(cached_tokens=64))
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)


def _client(effort_env: str):
    c = llm_mod.OpenAILLM.__new__(llm_mod.OpenAILLM)
    comp = _FakeCompletions()
    c._client = SimpleNamespace(chat=SimpleNamespace(completions=comp))
    c._effort = effort_env
    return c, comp


def test_openai_llm_sends_none_with_tools_and_returns_usage():
    c, comp = _client("")
    tools = [{"type": "function", "function": {"name": "x", "parameters": {"type": "object", "properties": {}}}}]
    out = asyncio.run(c.chat(model="gpt-5.6-luna", messages=[{"role": "user", "content": "hi"}], tools=tools,
                             timeout=5))
    assert comp.kw[0]["reasoning_effort"] == "none"
    assert out["usage"] == {"prompt": 100, "completion": 7, "cached": 64}
    asyncio.run(c.chat(model="gpt-5.6-luna", messages=[], tools=None, timeout=5))
    assert "reasoning_effort" not in comp.kw[1]          # no tools -> not sent


def test_openai_llm_env_override():
    c, comp = _client("low")
    asyncio.run(c.chat(model="gpt-6.1-terra", messages=[], tools=[{"type": "function", "function": {
        "name": "x", "parameters": {"type": "object", "properties": {}}}}], timeout=5))
    assert comp.kw[0]["reasoning_effort"] == "low"
