"""Application configuration for FocusPulse ADK."""

from __future__ import annotations

import os
import pathlib
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _safe_env_file() -> str | None:
    candidate = pathlib.Path(".env")
    try:
        if candidate.is_file() and os.access(candidate, os.R_OK):
            return str(candidate)
    except OSError:
        pass
    return None


class Settings(BaseSettings):
    """Typed runtime settings loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=_safe_env_file(),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Model configuration (works with either GEMINI_API_KEY or Vertex AI ADC)
    gemini_api_key: str | None = Field(default=None, alias="GEMINI_API_KEY")
    google_genai_use_vertexai: bool = Field(default=False, alias="GOOGLE_GENAI_USE_VERTEXAI")
    google_cloud_project: str | None = Field(default=None, alias="GOOGLE_CLOUD_PROJECT")
    google_cloud_location: str = Field(default="us-central1", alias="GOOGLE_CLOUD_LOCATION")

    scanner_model: str = Field(default="gemini-2.5-flash", alias="FOCUS_SCANNER_MODEL")
    rater_model: str = Field(default="gemini-2.5-flash", alias="FOCUS_RATER_MODEL")
    executor_model: str = Field(default="gemini-2.5-flash", alias="FOCUS_EXECUTOR_MODEL")
    coordinator_model: str = Field(default="gemini-2.5-flash", alias="FOCUS_COORDINATOR_MODEL")

    # Local durable storage paths
    data_dir: pathlib.Path = Field(default=pathlib.Path("./data"), alias="FOCUS_DATA_DIR")
    owner_name: str = Field(default="Alex Rivera", alias="FOCUS_OWNER_NAME")
    owner_email: str = Field(
        default="alex.rivera@northstar-labs.example",
        alias="FOCUS_OWNER_EMAIL",
    )
    timezone: str = Field(default="America/Chicago", alias="FOCUS_TIMEZONE")
    monitored_spaces_raw: str = Field(
        default="#eng-platform,#ai-research,#release-ops",
        alias="FOCUS_MONITORED_SPACES",
    )

    # Execution & safety switches
    offline_fallback: bool = Field(default=True, alias="FOCUS_OFFLINE_FALLBACK")
    use_mcp_subprocess: bool = Field(default=False, alias="FOCUS_USE_MCP_SUBPROCESS")
    max_rater_retries: int = Field(default=2, alias="FOCUS_MAX_RATER_RETRIES")

    # Observability
    otel_service_name: str = Field(default="focuspulse-adk", alias="OTEL_SERVICE_NAME")
    otel_exporter: str = Field(default="none", alias="OTEL_EXPORTER")
    otel_exporter_otlp_endpoint: str | None = Field(
        default=None, alias="OTEL_EXPORTER_OTLP_ENDPOINT"
    )
    log_level: str = Field(default="INFO", alias="FOCUS_LOG_LEVEL")

    # Web server
    host: str = Field(default="0.0.0.0", alias="HOST")
    port: int = Field(default=8080, alias="PORT")

    @property
    def resolved_data_dir(self) -> pathlib.Path:
        path = self.data_dir.expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def focus_db_path(self) -> pathlib.Path:
        return self.resolved_data_dir / "focus.db"

    @property
    def workspace_db_path(self) -> pathlib.Path:
        return self.resolved_data_dir / "synthetic_workspace.db"

    @property
    def memory_db_path(self) -> pathlib.Path:
        return self.resolved_data_dir / "adk_memory.db"

    @property
    def session_db_path(self) -> pathlib.Path:
        return self.resolved_data_dir / "adk_sessions.db"

    @property
    def monitored_spaces(self) -> list[str]:
        return [s.strip() for s in self.monitored_spaces_raw.split(",") if s.strip()]

    @property
    def llm_configured(self) -> bool:
        """Returns True when either AI Studio or Vertex AI credentials appear configured."""
        if self.gemini_api_key and self.gemini_api_key != "your-gemini-api-key-here":
            return True
        if self.google_genai_use_vertexai and self.google_cloud_project:
            return True
        return bool(os.environ.get("GOOGLE_API_KEY"))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Returns cached runtime settings."""
    return Settings()


def reset_settings_cache() -> None:
    """Clears the cached Settings instance (useful in tests)."""
    get_settings.cache_clear()
