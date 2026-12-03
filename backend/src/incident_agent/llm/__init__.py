"""LLM provider factory.

Chooses a provider based on :class:`Settings`. Always degrades safely to the
offline :class:`MockProvider` when mock mode is on or no API key is present,
so the agent is never hard-blocked on external credentials.
"""

from __future__ import annotations

from typing import Optional

from ..config import Settings, get_settings
from .base import LLMProvider, MockProvider


def build_llm(settings: Settings | None = None) -> LLMProvider:
    settings = settings or get_settings()
    provider = settings.effective_provider()

    if provider == "mock":
        return MockProvider(model=settings.resolved_model("mock"))

    api_key = settings.api_key_for(provider)
    model = settings.resolved_model(provider)

    if provider == "gemini":
        from .gemini import GeminiProvider

        return GeminiProvider(
            api_key=api_key,
            model=model,
            timeout_ms=settings.llm_timeout_ms,
            max_retries=settings.llm_max_retries,
        )
    if provider == "openai":
        from .openai_provider import OpenAIProvider

        return OpenAIProvider(api_key=api_key, model=model)
    if provider == "anthropic":
        from .anthropic_provider import AnthropicProvider

        return AnthropicProvider(api_key=api_key, model=model)

    # Unknown provider name -> safe fallback.
    return MockProvider(model=settings.resolved_model("mock"))


def build_llm_with_status(
    settings: Settings | None = None,
) -> tuple[Optional[LLMProvider], str, str, Optional[str]]:
    """Build an LLM provider and surface LIVE-mode configuration issues."""
    settings = settings or get_settings()
    if settings.mock_mode or settings.llm_provider == "mock":
        return (
            MockProvider(model=settings.resolved_model("mock")),
            "mock",
            "mock",
            None,
        )

    issue = settings.provider_issue()
    if issue is not None:
        return None, settings.llm_provider, "unconfigured", issue

    llm = build_llm(settings)
    if isinstance(llm, MockProvider):
        return (
            None,
            settings.llm_provider,
            "unconfigured",
            f"Unsupported LLM provider '{settings.llm_provider}'.",
        )
    return llm, llm.name, "ok", None


__all__ = ["LLMProvider", "MockProvider", "build_llm", "build_llm_with_status"]
