"""The catalog names the model Google serves rather than a retired alias."""
from __future__ import annotations

import pytest

from aibroker.providers.catalog import UnknownModel, resolve_pin
from aibroker.providers.media_inputs import GEMINI_MEDIA_INPUTS
from aibroker.providers.provider_specs.gemini import GEMINI_CHAT_LANES
from aibroker.providers.registry import model_for, reads_media, rotation_for


@pytest.mark.parametrize("capability", [*GEMINI_CHAT_LANES, "vision"])
def test_default_and_rotation_do_not_request_retired_flash(capability: str) -> None:
    primary = model_for("gemini", capability)
    rotation = rotation_for("gemini", capability)
    assert "gemini/gemini-2.5-flash" not in (primary, *rotation)
    assert primary not in rotation
    if capability not in {"prefilter", "translate"}:
        assert primary == "gemini/gemini-3.5-flash-lite"


@pytest.mark.parametrize("model", ["gemini/gemini-2.5-flash", "gemini/gemini-4-argon"])
def test_retired_model_is_rejected_instead_of_silently_redirected(model: str) -> None:
    with pytest.raises(UnknownModel):
        resolve_pin(model, "chat:fast", ["gemini"])


def test_current_vision_primary_preserves_video_and_pdf_inputs() -> None:
    assert reads_media(model_for("gemini", "vision"), GEMINI_MEDIA_INPUTS)


def test_supported_lite_utility_bucket_is_kept() -> None:
    for capability in ("prefilter", "translate"):
        assert model_for("gemini", capability) == "gemini/gemini-2.5-flash-lite"
        assert rotation_for("gemini", capability)[0] == "gemini/gemini-3.5-flash-lite"
