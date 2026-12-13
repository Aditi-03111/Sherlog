"""Application configuration.

All settings are read from environment variables (and an optional ``.env``
file). Every integration is optional — with no configuration the agent runs
fully in *mock mode* using synthetic evidence, so it works out of the box.
"""

from __future__ import annotations

import socket
from functools import lru_cache
from typing import Literal, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LLMProviderName = Literal["gemini", "openai", "anthropic", "mock"]

# Sensible default models per provider, used when LLM_MODEL is not set.
DEFAULT_MODELS: dict[str, str] = {
    "gemini": "gemini-3.5-flash-lite",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-sonnet-latest",
    "mock": "rule-based-v1",
}


class Settings(BaseSettings):
    """Typed application settings loaded from the environment."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---- App ----
    app_name: str = "aegis"
    app_env: Literal["development", "production"] = "development"
    app_instance_id: Optional[str] = None
    log_level: str = "INFO"
    host: str = "0.0.0.0"
    port: int = 8000

    # ---- LLM ----
    llm_provider: LLMProviderName = "gemini"
    llm_model: Optional[str] = None
    gemini_api_key: Optional[str] = None
    openai_api_key: Optional[str] = None
    anthropic_api_key: Optional[str] = None

    # ---- Global mock switch ----
    mock_mode: bool = True

    # ---- Prometheus ----
    prometheus_url: Optional[str] = None

    # ---- Alertmanager ----
    alertmanager_url: Optional[str] = None

    # ---- Loki ----
    loki_url: Optional[str] = None

    # ---- OpenTelemetry / Jaeger Tracing ----
    jaeger_url: Optional[str] = None

    # ---- Kubernetes ----
    kubeconfig: Optional[str] = None
    k8s_namespace: str = "default"

    # ---- GitHub ----
    github_token: Optional[str] = None
    github_repo: Optional[str] = None
    github_api_base: str = "https://api.github.com"

    # ---- Jenkins ----
    jenkins_url: Optional[str] = None
    jenkins_user: Optional[str] = None
    jenkins_token: Optional[str] = None

    # ---- Storage ----
    database_url: Optional[str] = None
    redis_url: Optional[str] = None
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_timeout_seconds: float = 10.0
    db_pool_recycle_seconds: int = 1800

    # ---- Concurrency & Background Jobs ----
    enable_parallel_collectors: bool = True
    collector_max_workers: int = 7
    job_poll_timeout_seconds: int = 2
    job_lock_ttl_seconds: int = 180
    report_lock_ttl_seconds: int = 30

    # ---- Security & Reliability ----
    api_auth_token: Optional[str] = None
    allow_unauthenticated_production: bool = False
    llm_timeout_ms: int = 30_000
    llm_max_retries: int = 2
    collector_timeout_seconds: float = 10.0
    collector_max_retries: int = 1

    # ---- Topology, Validation & Remediation Persistence ----
    service_dependencies_json: Optional[str] = None
    topology_file: Optional[str] = None
    aegis_ml_enabled: bool = False
    aegis_ml_model_path: str = "validate.joblib"
    aegis_ml_sha256: str = Field("", pattern=r"^(?:[a-f0-9]{64})?$")
    aegis_ml_strategy: Literal["auto", "deterministic"] = "auto"
    aegis_ml_calibration_enabled: bool = False
    aegis_ml_default_budget_seconds: float = Field(30, gt=0, le=3600)
    aegis_ml_fallback_enabled: bool = True

    test_history_path: Optional[str] = None
    test_model_path: Optional[str] = None
    junit_reports_dir: Optional[str] = None
    remediation_state_path: Optional[str] = None

    @field_validator(
        "app_instance_id",
        "llm_model",
        "gemini_api_key",
        "openai_api_key",
        "anthropic_api_key",
        "prometheus_url",
        "alertmanager_url",
        "loki_url",
        "jaeger_url",
        "kubeconfig",
        "github_token",
        "github_repo",
        "jenkins_url",
        "jenkins_user",
        "jenkins_token",
        "database_url",
        "redis_url",
        "api_auth_token",
        "service_dependencies_json",
        "topology_file",
        "test_history_path",
        "test_model_path",
        "junit_reports_dir",
        "remediation_state_path",
        mode="before",
    )
    @classmethod
    def _clean_optional_env_str(cls, value: Optional[str]) -> Optional[str]:
        """Treat blank values or Docker Compose comment-only values as unset."""
        if not isinstance(value, str):
            return value
        stripped = value.strip()
        if not stripped or stripped.startswith("#"):
            return None
        return stripped

    # ------------------------------------------------------------------ #
    # Derived helpers
    # ------------------------------------------------------------------ #
    def api_key_for(self, provider: str) -> Optional[str]:
        return {
            "gemini": self.gemini_api_key,
            "openai": self.openai_api_key,
            "anthropic": self.anthropic_api_key,
        }.get(provider)

    def resolved_instance_id(self) -> str:
        return self.app_instance_id or socket.gethostname()

    def resolved_model(self, provider: str) -> str:
        return self.llm_model or DEFAULT_MODELS.get(provider, "rule-based-v1")

    def effective_provider(self) -> str:
        """Return the provider that will actually be used.

        Falls back to ``mock`` when global mock mode is on, or when the
        configured provider has no API key available.
        """
        if self.mock_mode:
            return "mock"
        if self.llm_provider == "mock":
            return "mock"
        if not self.api_key_for(self.llm_provider):
            return "mock"
        return self.llm_provider

    def provider_issue(self) -> Optional[str]:
        """Return an explicit configuration error if LIVE mode lacks a key."""
        if self.mock_mode or self.llm_provider == "mock":
            return None
        if not self.api_key_for(self.llm_provider):
            return (
                f"LLM provider '{self.llm_provider}' has no API key configured "
                "while MOCK_MODE=false."
            )
        return None


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
