"""Agents on Claude or OpenAI: the model picks the provider and the service."""

import pytest

from numen.models import Agent, LLMConfig, Settings

bot = pytest.importorskip("numen.bot")


def test_the_model_decides_the_provider():
    assert LLMConfig(model="claude-opus-5-5").provider == "anthropic"
    assert LLMConfig(model="gpt-4.1").provider == "openai"
    # A stored agent saying the wrong provider is corrected on load.
    a = Agent.model_validate({**Agent(name="T").model_dump(), "llm": {"provider": "openai", "model": "claude-opus-5-5"}})
    assert a.llm.provider == "anthropic"


def test_claude_agents_get_the_anthropic_service_with_the_anthropic_key():
    s = Settings(openai_api_key="sk-openai", anthropic_api_key="sk-ant-test")
    llm, warm = bot.make_llm("claude-opus-5-5", "You are Ava.", s)
    assert isinstance(llm, bot.AnthropicLLMService)
    assert llm._client.api_key == "sk-ant-test"
    assert llm._settings.model == "claude-opus-5-5" and callable(warm)


def test_gpt_agents_keep_the_openai_service():
    s = Settings(openai_api_key="sk-openai", anthropic_api_key="sk-ant-test")
    llm, _ = bot.make_llm("gpt-4.1", "You are Ava.", s)
    assert isinstance(llm, bot.OpenAILLMService)
    assert llm._client.api_key == "sk-openai"


def test_the_anthropic_key_is_a_secret():
    from numen import api
    from numen.models import SECRET_FIELDS
    assert "anthropic_api_key" in api.SECRETS and "anthropic_api_key" in SECRET_FIELDS["settings"]
