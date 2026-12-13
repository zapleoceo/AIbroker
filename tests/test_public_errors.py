"""Clients get the facts of a failed provider call, never the exception's own text."""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from aibroker.providers.gemini_image import ImageRejected, ImageRequest
from aibroker.providers.public_errors import public_detail, public_error, public_rejection
from aibroker.services import attempt as att
from aibroker.services import image_service, llm_service
from aibroker.services.attempt import Attempt, AttemptResult, Flow, run_attempt
from aibroker.telemetry.request_context import request_scope

_URL = "https://api.provider.example/v1/accounts/0123456789abcdef0123456789abcdef/run?key=abc"
_KEY = "sk-proj-abcd****************wxyz"
_LEAKY = f"{_URL} org-AbC123def456 {_KEY} user@example.com"
_PRIVATE = ("api.provider.example", "0123456789abcdef", "AbC123", "abcd*", "wxyz",
            "user@example.com")


def _assert_clean(text: str) -> None:
    for secret in _PRIVATE:
        assert secret not in text, f"{secret!r} leaked in {text!r}"


class _HTTPError(RuntimeError):
    def __init__(self, status: int, text: str) -> None:
        super().__init__(text)
        self.status_code = status


class NotFoundError(_HTTPError):
    pass


@pytest.mark.parametrize(("exc", "expected"), [
    (_HTTPError(429, f"rate limit {_LEAKY}"), "rate_limited (HTTP 429), retryable"),
    (_HTTPError(401, f"bad key {_LEAKY}"), "provider_auth_error (HTTP 401), retryable"),
    (TimeoutError(f"timeout {_LEAKY}"), "timeout, retryable"),
    (_HTTPError(503, f"overloaded {_LEAKY}"), "provider_error (HTTP 503), retryable"),
    (RuntimeError(f"unreachable {_LEAKY}"), "provider_error, retryable"),
    (_HTTPError(400, f"bad schema {_LEAKY}"), "request_rejected (HTTP 400), not retryable"),
    (_HTTPError(413, f"request entity too large {_LEAKY}"),
     "request_too_large (HTTP 413), not retryable"),
    (NotFoundError(404, f"model_not_found {_LEAKY}"),
     "model_unavailable (HTTP 404), not retryable"),
])
def test_public_error_states_what_a_client_can_act_on(exc, expected):
    with request_scope("req-12345678"):
        text = public_error(exc, "voyage")
    assert text == f"provider voyage: {expected}, request_id=req-12345678"


def test_public_error_without_a_request_scope_has_no_request_id():
    assert public_error(RuntimeError("boom"), "") == "provider: provider_error, retryable"


def test_public_detail_keeps_the_providers_reason_and_drops_the_rest():
    body = json.dumps({"error": {"message":
                                 "The specified schema produces a constraint that has too many "
                                 f"states for serving. See {_LEAKY} at 10.1.2.3 "
                                 "project_number:123456789012 projects/my-proj-4711"}})
    text = public_detail(RuntimeError(f"Error code: 400 {body}"))
    assert "too many states for serving" in text
    _assert_clean(text)
    for secret in ("10.1.2.3", "123456789012", "my-proj-4711"):
        assert secret not in text


@pytest.mark.parametrize("plain", [
    "too many states",
    "maximum context length is 131072 tokens, however you requested 140000",
    "model gemini-3.1-flash-image-preview does not support response_format",
    "gemini-video returned no clip (prompt refused or filtered)",
])
def test_public_detail_leaves_ordinary_text_alone(plain):
    assert public_detail(RuntimeError(plain)) == plain


def test_public_rejection_keeps_the_transport_head():
    body = json.dumps({"error": {"message": f"blocked, see {_URL}"}})
    text = public_rejection(ImageRejected(f"gemini-image HTTP 400: {body}"))
    assert text == "gemini-image HTTP 400: blocked, see [url]"
    # A body cut in half (the transports keep 300 characters) is scrubbed whole.
    cut = public_rejection(ImageRejected(f'gemini-image HTTP 400: {{"message": "see {_URL}'))
    _assert_clean(cut)


def _key() -> SimpleNamespace:
    return SimpleNamespace(id=1, tier="paid", provider="voyage", label="paid1",
                           token_encrypted=b"x", account_id=None)


def _wire_attempt(monkeypatch) -> None:
    monkeypatch.setattr(att, "decrypt", lambda _: "plain")
    monkeypatch.setattr(att, "reserve_cost", AsyncMock(return_value=None))
    monkeypatch.setattr(att, "record_usage", AsyncMock(return_value=1))
    monkeypatch.setattr(att, "_penalize", AsyncMock(return_value="error"))


async def _failed(monkeypatch, exc: Exception) -> AttemptResult:
    _wire_attempt(monkeypatch)

    async def call(_plain: str):
        raise exc
    return await run_attempt(Attempt(
        key=_key(), project=SimpleNamespace(id=1, name="p"), provider="voyage",
        model="voyage/voyage-4", capability="embedding", workflow=None, call=call))


@pytest.mark.parametrize("exc", [
    _HTTPError(503, f"overloaded {_LEAKY}"),
    NotFoundError(404, f"model_not_found {_LEAKY}"),
])
async def test_the_failure_text_is_safe_and_the_log_keeps_the_detail(monkeypatch, caplog, exc):
    with caplog.at_level(logging.WARNING, logger="aibroker"), request_scope("req-12345678"):
        res = await _failed(monkeypatch, exc)
        text = llm_service._failure_text(res)
    assert res.provider == "voyage"
    assert text.startswith("provider voyage: ") and text.endswith("request_id=req-12345678")
    _assert_clean(text)
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "api.provider.example" in logged and "request_id=req-12345678" in logged


async def test_a_rejected_chat_request_keeps_the_reason_without_the_private_parts(monkeypatch):
    async def rejecting(a):
        return AttemptResult(Flow.REQUEST_REJECTED, provider="gemini", error=_HTTPError(
            400, f'{{"message": "too many states, see {_URL}"}}'))
    monkeypatch.setattr(llm_service, "run_attempt", rejecting)
    monkeypatch.setattr(llm_service, "chain_for", lambda cap: ["gemini"])
    monkeypatch.setattr(llm_service, "model_for", lambda p, c: f"{p}/m")
    monkeypatch.setattr(llm_service, "pick_and_reserve", AsyncMock(return_value=_key()))
    monkeypatch.setattr(llm_service.affinity, "lookup_route", AsyncMock(return_value=None))
    out = await llm_service.run_chat(
        project=SimpleNamespace(id=7, name="p"), capability="structured",
        messages=[{"role": "user", "content": "hi"}], model=None, max_tokens=64,
        temperature=0.7, response_format=None, workflow="w")
    assert isinstance(out, llm_service.RequestRejected)
    assert out.message == "too many states, see [url]"


async def test_a_refused_image_request_reaches_the_client_scrubbed(monkeypatch):
    async def refused(a):
        return AttemptResult(Flow.REQUEST_REJECTED, provider="gemini",
                             error=ImageRejected(f"gemini-image HTTP 400: bad prompt, see {_URL}"))
    monkeypatch.setattr(image_service, "run_attempt", refused)
    monkeypatch.setattr(image_service, "pick_and_reserve", AsyncMock(return_value=_key()))
    with pytest.raises(ImageRejected) as err:
        await image_service.run_image(
            project=SimpleNamespace(id=1, name="p"), request=ImageRequest(prompt="x"),
            model=None, workflow=None)
    assert str(err.value) == "gemini-image HTTP 400: bad prompt, see [url]"
