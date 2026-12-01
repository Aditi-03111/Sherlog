"""Google Gemini provider using the ``google-genai`` SDK."""

from __future__ import annotations

from .base import LLMProvider


class GeminiProvider(LLMProvider):
    name = "gemini"

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.5-flash-lite",
        timeout_ms: int = 30_000,
    ) -> None:
        super().__init__(model)
        self.api_key = api_key
        self.timeout_ms = timeout_ms
        self._client_obj = None  # lazily constructed client

    def _client(self):
        if self._client_obj is None:
            from google import genai  # lazy import
            from google.genai import types

            self._client_obj = genai.Client(
                api_key=self.api_key,
                http_options=types.HttpOptions(timeout=self.timeout_ms),
            )
        return self._client_obj

    def complete(self, system: str, user: str) -> str:
        from google.genai import types

        client = self._client()
        response = client.models.generate_content(
            model=self.model,
            contents=user,
            config=types.GenerateContentConfig(
                system_instruction=system,
                temperature=0.1,
                response_mime_type="application/json",
            ),
        )
        return (response.text or "").strip()
