from __future__ import annotations

import httpx
from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    app_name: str = "K8Pilot"
    debug: bool = True

    # Database
    database_url: str = "postgresql+asyncpg://k8pilot:k8pilot@localhost:5432/k8pilot"

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # Kubernetes
    kube_config_path: str | None = None  # None = use default ~/.kube/config
    kube_context: str | None = None
    k8pilot_read_only: bool = False

    # Prometheus
    prometheus_url: str = "http://localhost:9090"

    # LLM (Ollama)
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "llama3"

    k8pilot_api_token: SecretStr = SecretStr("")
    incident_webhook_url: SecretStr = SecretStr("")

    @field_validator("incident_webhook_url")
    @classmethod
    def validate_incident_webhook_url(cls, value: SecretStr) -> SecretStr:
        raw_url = value.get_secret_value().strip()
        if not raw_url:
            return SecretStr("")
        try:
            url = httpx.URL(raw_url)
        except httpx.InvalidURL:
            raise ValueError("INCIDENT_WEBHOOK_URL must be an HTTPS URL") from None
        if url.scheme != "https" or not url.host or url.userinfo:
            raise ValueError("INCIDENT_WEBHOOK_URL must be an HTTPS URL without userinfo")
        return SecretStr(raw_url)

    class Config:
        env_file = ".env"
        hide_input_in_errors = True


settings = Settings()
