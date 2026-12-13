"""Security helpers: secret redaction, API authentication, and audit logging."""

from __future__ import annotations

import hmac
import logging
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from fastapi import HTTPException, Request, status

from .config import Settings, get_settings

_AUDIT_LOGGER = logging.getLogger("aegis.audit")

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"AIza[0-9A-Za-z\-_]{20,}"), "[REDACTED_GEMINI_KEY]"),
    (re.compile(r"sk-(?:ant-|proj-)?[0-9A-Za-z\-_]{16,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"gh[pousr]_[0-9A-Za-z]{20,}"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"github_pat_[0-9A-Za-z_]{20,}"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(https?://[^:\s/@]+:)[^@\s/]+(@)"), r"\1[REDACTED]\2"),
    (
        re.compile(
            r"(?i)((?:api_?key|access_?token|auth_?token|secret|password)\s*[=:]\s*)([^\s,;\"'&]+)"
        ),
        r"\1[REDACTED]",
    ),
]


def collect_runtime_secrets(settings: Settings | None = None) -> list[str]:
    """Return configured non-empty secret strings so they can be scrubbed from output."""
    if settings is None:
        return []
    candidates = [
        settings.gemini_api_key,
        settings.openai_api_key,
        settings.anthropic_api_key,
        settings.github_token,
        settings.jenkins_token,
        settings.api_auth_token,
    ]
    return [c for c in candidates if isinstance(c, str) and len(c) >= 6]


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub API keys, tokens, and credentialed URLs from text."""
    if not text:
        return text
    cleaned = text
    for secret in extra_secrets:
        if secret and len(secret) >= 6 and secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def redact_value(value: Any, extra_secrets: Iterable[str] = ()) -> Any:
    """Recursively redact secrets inside strings, lists, and dicts."""
    secrets = list(extra_secrets)
    if isinstance(value, str):
        return redact_secrets(value, secrets)
    if isinstance(value, list):
        return [redact_value(item, secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item, secrets) for item in value)
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            key_lower = str(k).lower()
            if any(tok in key_lower for tok in ("api_key", "password", "secret", "token")) and isinstance(
                v, str
            ) and v:
                out[k] = "[REDACTED]"
            else:
                out[k] = redact_value(v, secrets)
        return out
    return value


def extract_bearer_or_api_key(request: Request) -> Optional[str]:
    """Extract token from ``Authorization: Bearer ...`` or ``X-API-Key``."""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    api_key = request.headers.get("x-api-key", "").strip()
    return api_key or None


def require_api_auth(request: Request) -> None:
    """Enforce API authentication when configured or in hardened production mode."""
    settings = get_settings()
    configured_token = settings.api_auth_token
    if not configured_token:
        if settings.app_env == "production" and not settings.allow_unauthenticated_production:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "API authentication is required in production mode. "
                    "Set API_AUTH_TOKEN before exposing this deployment."
                ),
            )
        return

    provided = extract_bearer_or_api_key(request)
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), configured_token.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        )


def emit_audit_event(
    event_type: str,
    *,
    actor: str = "system",
    target: str = "",
    details: dict[str, Any] | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Create and log a redacted structured audit record."""
    secrets = collect_runtime_secrets(settings or get_settings())
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event_type": event_type,
        "actor": redact_secrets(actor, secrets),
        "target": redact_secrets(target, secrets),
        "details": redact_value(details or {}, secrets),
    }
    _AUDIT_LOGGER.info("AUDIT %s", payload)
    return payload
