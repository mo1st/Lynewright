"""A slot for pictures accepts only a saved provider that can make them."""
from __future__ import annotations

import pytest

from app.services import model_slots


def _settings(provider: str):
    return lambda db, profile_id, *, kind, image_model: {"provider": provider, "model": image_model}


@pytest.mark.parametrize("provider", ["openai", "openai_compatible", "gemini", "codex"])
def test_a_provider_that_makes_pictures_is_used(monkeypatch, provider: str) -> None:
    monkeypatch.setattr(model_slots, "_profile_settings", _settings(provider))
    assert model_slots.saved_provider_settings(None, 1, kind="image", model="m", label="Covers")["provider"] == provider


def test_a_provider_without_pictures_is_refused_with_a_reason(monkeypatch) -> None:
    monkeypatch.setattr(model_slots, "_profile_settings", _settings("anthropic"))
    with pytest.raises(model_slots.ModelSlotNotConfigured, match="cannot make pictures"):
        model_slots.saved_provider_settings(None, 1, kind="image", model="m", label="Covers")
