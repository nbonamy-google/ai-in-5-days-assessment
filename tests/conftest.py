"""Shared pytest fixtures isolating SQLite state and settings per test."""

from __future__ import annotations

import pathlib

import pytest

from focus_agent.config import reset_settings_cache


@pytest.fixture()
def isolated_data_dir(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """Provides a clean temporary FOCUS_DATA_DIR with deterministic offline fallback enabled."""
    data_dir = tmp_path / "focus_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FOCUS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("FOCUS_OFFLINE_FALLBACK", "true")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "false")
    monkeypatch.setenv("OTEL_EXPORTER", "none")
    reset_settings_cache()
    yield data_dir
    reset_settings_cache()
