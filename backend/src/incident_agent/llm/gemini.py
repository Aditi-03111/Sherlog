"""Google Gemini provider using the ``google-genai`` SDK."""

from __future__ import annotations

import time
from typing import Optional

from ..models import LLMUsage
from ..security import redact_secrets
from .base import LLMProvider, LLMProviderError
from .prompts import GeminiRCASchema

# Published per-million token estimates (USD) used solely for reproducible
# benchmark accounting; falls back to conservative Flash-Lite defaults.
_MODEL_PRICE_PER_1M_USD: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.075, 0.30),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.0-flash": (0.10, 0.40),
    "gemini-1.5-flash": (0.075, 0.30),
}


def estimate_gemini_cost_usd(
    model: str, prompt_tokens: int, completion_tokens: int
) -> float:
    in_rate, out_rate = _MODEL_PRICE_PER_1M_USD.get(model, (0.10, 0.40))
    cost = (prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000.0
    return round(cost, 6)


def _classify_gemini_error(exc: Exception) -> str:
    msg = str(exc).lower()
    if any(tok in msg for tok in ("429", "rate limit", "rate_limit", "resource_exhausted", "quota")):
        return "rate_limit"
    if any(tok in msg for tok in ("timeout", "timed out", "deadline exceeded", "504")):
        return "timeout"
    if any(tok in msg for tok in ("401", "403", "api key", "api_key_invalid", "permission_denied", "unauthenticated")):
        return "auth"
    if isinstance(exc, TimeoutError):
        return "timeout"
    return "unknown"


class GeminiProvider(LLMProvider):
    name = "gemini"

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.5-flash-lite",
        timeout_ms: int = 30_000,
        max_retries: int = 2,
        retry_base_delay_s: float = 0.5,
    ) -> None:
        super().__init__(model)
        self.api_key = api_key
        self.timeout_ms = timeout_ms
        self.max_retries = max(0, max_retries)
        self.retry_base_delay_s = max(0.0, retry_base_delay_s)
        self._client_obj = None  # lazily constructed client

    def _build_http_options(self, genai_module, types_module):
        """Build HttpOptions across google-genai 0.3.x and >=1.0."""
        http_cls = getattr(types_module, "HttpOptions", None)
        if http_cls is not None:
            return http_cls(timeout=self.timeout_ms)
        api_client_mod = getattr(genai_module, "_api_client", None)
        legacy_cls = getattr(api_client_mod, "HttpOptions", None) if api_client_mod else None
        if legacy_cls is not None:
            return legacy_cls(timeout=self.timeout_ms)
        return {"timeout": self.timeout_ms}

    def _client(self):
        if self._client_obj is None:
            from google import genai  # lazy import
            from google.genai import types

            http_opts = self._build_http_options(genai, types)
            self._client_obj = genai.Client(
                api_key=self.api_key,
                http_options=http_opts,
            )
        return self._client_obj

    def _extract_usage(self, response, latency_ms: int, attempts: int) -> LLMUsage:
        usage = getattr(response, "usage_metadata", None)
        prompt_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
        completion_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
        total_tokens = int(
            getattr(usage, "total_token_count", 0) or (prompt_tokens + completion_tokens)
        )
        return LLMUsage(
            provider=self.name,
            model=self.model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            estimated_cost_usd=estimate_gemini_cost_usd(
                self.model, prompt_tokens, completion_tokens
            ),
            latency_ms=latency_ms,
            attempts=attempts,
        )

    def complete(self, system: str, user: str) -> str:
        from google.genai import types

        client = self._client()
        started = time.perf_counter()
        last_exc: Optional[Exception] = None
        last_kind = "unknown"

        config_kwargs = dict(
            system_instruction=system,
            temperature=0.1,
            response_mime_type="application/json",
            response_schema=GeminiRCASchema,
        )
        try:
            gen_config = types.GenerateContentConfig(**config_kwargs)
        except (TypeError, ValueError):
            config_kwargs.pop("response_schema", None)
            gen_config = types.GenerateContentConfig(**config_kwargs)

        for attempt in range(1, self.max_retries + 2):
            try:
                response = client.models.generate_content(
                    model=self.model,
                    contents=user,
                    config=gen_config,
                )
                latency_ms = round((time.perf_counter() - started) * 1000)
                self.last_usage = self._extract_usage(response, latency_ms, attempt)
                return (response.text or "").strip()
            except Exception as exc:  # noqa: BLE001
                # google-genai 0.3.x rejects nested $ref/$defs in Pydantic response_schema;
                # fall back to response_mime_type="application/json" + Pydantic validation.
                exc_msg = str(exc)
                if (
                    "response_schema" in config_kwargs
                    and (
                        "$ref" in exc_msg
                        or "validation errors for Schema" in exc_msg
                        or "no attribute 'upper'" in exc_msg
                    )
                ):
                    config_kwargs.pop("response_schema", None)
                    gen_config = types.GenerateContentConfig(**config_kwargs)
                    try:
                        response = client.models.generate_content(
                            model=self.model,
                            contents=user,
                            config=gen_config,
                        )
                        latency_ms = round((time.perf_counter() - started) * 1000)
                        self.last_usage = self._extract_usage(response, latency_ms, attempt)
                        return (response.text or "").strip()
                    except Exception as inner_exc:  # noqa: BLE001
                        exc = inner_exc

                last_exc = exc
                last_kind = _classify_gemini_error(exc)
                retryable = last_kind in ("rate_limit", "timeout") or "503" in str(exc)
                if retryable and attempt <= self.max_retries:
                    delay = min(4.0, self.retry_base_delay_s * (2 ** (attempt - 1)))
                    if delay > 0:
                        time.sleep(delay)
                    continue
                break

        latency_ms = round((time.perf_counter() - started) * 1000)
        self.last_usage = LLMUsage(
            provider=self.name,
            model=self.model,
            latency_ms=latency_ms,
            attempts=min(self.max_retries + 1, max(1, attempt)),
        )
        clean_msg = redact_secrets(str(last_exc), [self.api_key])
        raise LLMProviderError(clean_msg, error_kind=last_kind) from last_exc
