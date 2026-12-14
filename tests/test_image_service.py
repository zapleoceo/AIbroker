"""Image lane: providers/gemini_image.py, services/image_service.py,
POST /v1/images/jobs and the poll shape. No real provider is called."""
from __future__ import annotations

import base64
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import aibroker.providers.gemini_image as gi
import aibroker.services.image_service as svc
from aibroker.main import app
from aibroker.providers import catalog
from aibroker.providers import transport as t
from aibroker.providers.provider_errors import (
    billed_usage_of,
    classify_provider_error,
    is_timeout,
)
from aibroker.providers.registry import model_for, model_spec
from aibroker.routes import images, proxy
from aibroker.routing.chains import CAPABILITY_CHAINS, scope_for
from aibroker.routing.cost_guard import CostGuardError
from aibroker.services.llm_service import _BudgetExhausted
from tests.test_routes_proxy import _make_project

client = TestClient(app)
PROJECT = SimpleNamespace(id=1, name="sim")
MODEL = "gemini/gemini-3.1-flash-image"
JPEG = b"\xff\xd8\xff\xe0fake-jpeg"


def _png(color=(200, 10, 10), fmt="PNG") -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, fmt)
    return buf.getvalue()


REQ = gi.ImageRequest(prompt="Марина в кафе", references=((_png(), "image/png"),),
                      aspect_ratio="9:16", image_size="1K")


def _reply(parts=None, usage=None, **extra) -> dict:
    parts = parts if parts is not None else [
        {"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(JPEG).decode()}}]
    return {"candidates": [{"content": {"parts": parts}, "finishReason": "STOP"}],
            "usageMetadata": usage or {"promptTokenCount": 544, "candidatesTokenCount": 1429},
            "modelVersion": "gemini-3.1-flash-image", **extra}


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(gi, "get_settings", lambda: SimpleNamespace(GEMINI_IMAGE_TIMEOUT_S=5.0))


def _post_returns(monkeypatch, status, payload=None, exc=None):
    calls = []

    async def fake(url, api_key, body, timeout):
        calls.append({"url": url, "key": api_key, "body": body})
        if exc is not None:
            raise exc
        req = httpx.Request("POST", url)
        if isinstance(payload, dict):
            return httpx.Response(status, json=payload, request=req)
        return httpx.Response(status, text=payload or "", request=req)
    monkeypatch.setattr(gi, "_post_gemini_image", fake)
    return calls


# ─── registry / catalog ──────────────────────────────────────────────────


def test_image_is_its_own_paid_gemini_lane():
    assert CAPABILITY_CHAINS["image"] == ["gemini"]
    assert scope_for("image") == "llm:image"
    assert model_for("gemini", "image") == MODEL
    for mid in (MODEL, gi.NANO_BANANA_3, "gemini/gemini-3-pro-image", "gemini/gemini-3.1-flash-lite-image"):
        spec = model_spec(mid)
        assert spec.transport == "gemini_image" and "image" in spec.capabilities
        assert spec.input_usd_per_mtok and spec.output_usd_per_mtok


def test_catalog_lists_image_models_with_image_output():
    rows = {r["id"]: r for r in catalog.listing()}
    row3 = rows[gi.NANO_BANANA_3]
    assert row3["capabilities"] == ["image"]
    assert row3["output_modalities"] == ["image"] and row3["modalities"] == ["text", "image"]
    assert catalog.resolve_pin("gemini-nano-banana-3", "image", ["gemini"])[0].model == gi.NANO_BANANA_3
    row = rows["gemini/gemini-3-pro-image"]
    assert row["output_modalities"] == ["image"] and row["modalities"] == ["text", "image"]
    assert catalog.resolve_pin("gemini-3-pro-image", "image", ["gemini"])[0].model == \
        "gemini/gemini-3-pro-image"
    with pytest.raises(catalog.UnknownModel):
        catalog.resolve_pin("gemini-3.5-flash", "image", ["gemini"])


def test_transport_is_registered():
    assert isinstance(t.transport_for(MODEL), gi.GeminiImageTransport)
    assert isinstance(t.transport_for(MODEL), t.ImageTransport)


# ─── transport ───────────────────────────────────────────────────────────


def test_body_puts_references_first_and_asks_for_an_image():
    body = gi.image_body(REQ)
    parts = body["contents"][0]["parts"]
    assert parts[0]["inline_data"]["mime_type"] == "image/png"
    assert parts[-1] == {"text": "Марина в кафе"}
    assert body["generationConfig"] == {"responseModalities": ["IMAGE"],
                                        "imageConfig": {"imageSize": "1K",
                                                        "aspectRatio": "9:16"}}
    bare = gi.image_body(gi.ImageRequest(prompt="p"))
    assert bare["generationConfig"]["imageConfig"] == {"imageSize": "1K"}


def test_cost_and_reservation():
    assert gi.image_cost(MODEL, 544, 1429) == pytest.approx((544 * 0.5 + 1429 * 60) / 1e6)
    assert gi.image_cost("no/such", 1, 1) == 0.0
    one = gi.estimate_image_cost(MODEL, gi.ImageRequest(prompt="p"))
    two = gi.estimate_image_cost(MODEL, REQ)
    big = gi.estimate_image_cost(MODEL, gi.ImageRequest(prompt="p", image_size="4K"))
    assert one < two and one < big
    assert one >= gi.image_cost(MODEL, 0, 1120)


async def test_success_decodes_the_image_and_prices_it(monkeypatch):
    calls = _post_returns(monkeypatch, 200, _reply())
    image, meta = await gi.generate_via_gemini(model=MODEL, request=REQ, api_key="k")
    assert image == JPEG
    assert calls[0]["url"].endswith("/models/gemini-3.1-flash-image:generateContent")
    assert (meta["mime_type"], meta["tokens_in"], meta["tokens_out"]) == ("image/jpeg", 544, 1429)
    assert meta["cost_usd"] == pytest.approx(gi.image_cost(MODEL, 544, 1429))


async def test_nano_banana_3_pins_transport_returns_final_image_and_prices_modalities(monkeypatch):
    usage = {"promptTokenCount": 1150, "candidatesTokenCount": 1700, "thoughtsTokenCount": 100,
             "candidatesTokensDetails": [{"modality": "IMAGE", "tokenCount": 1680},
                                         {"modality": "TEXT", "tokenCount": 20}]}
    payload = _reply(usage=usage, modelVersion="gemini-nano-banana-3")
    payload["candidates"][0]["content"]["parts"].insert(
        0, {"thought": True, "inlineData": {"mimeType": "image/png", "data": "eA=="}})
    calls = _post_returns(monkeypatch, 200, payload)
    req = gi.ImageRequest(prompt="still life", references=REQ.references, image_size="2K")
    image, meta = await gi.generate_via_gemini(model=gi.NANO_BANANA_3, request=req, api_key="k")
    assert image == JPEG
    assert calls[0]["url"].endswith("/models/gemini-nano-banana-3:generateContent")
    config = calls[0]["body"]["generationConfig"]
    assert config == {
        "responseModalities": ["TEXT", "IMAGE"],
        "thinkingConfig": {"includeThoughts": False},
        "imageConfig": {"imageSize": "2K"},
    }
    assert meta["cost_usd"] == pytest.approx((1150 * 1.50 + 1680 * 30 + 120 * 7.50) / 1e6)
    assert gi.estimate_image_cost(gi.NANO_BANANA_3, req) > meta["cost_usd"]
    with pytest.raises(gi.ImageRejected, match="1K or 2K"):
        gi.image_body(gi.ImageRequest(prompt="p", image_size="4K"), gi.NANO_BANANA_3)


async def test_nb3_missing_candidate_usage_still_prices_the_returned_image(monkeypatch):
    _post_returns(monkeypatch, 200, _reply(usage={"thoughtsTokenCount": 5}))
    _, meta = await gi.generate_via_gemini(model=gi.NANO_BANANA_3, request=REQ, api_key="k")
    assert meta["tokens_out"] == 1125
    assert meta["cost_usd"] == pytest.approx((1120 * 30 + 5 * 7.50) / 1e6)


async def test_missing_usage_falls_back_to_the_size_table(monkeypatch):
    _post_returns(monkeypatch, 200, _reply(usage={"promptTokenCount": 10}))
    _, meta = await gi.generate_via_gemini(model=MODEL, request=REQ, api_key="k")
    assert meta["tokens_out"] == 1120


@pytest.mark.parametrize(("payload", "needle"), [
    ({"promptFeedback": {"blockReason": "SAFETY"}}, "SAFETY"),
    (_reply(parts=[{"text": "I can't make that"}]), "can't make that"),
    ({"candidates": []}, "no candidates"),
])
async def test_a_reply_without_an_image_is_a_rejection(monkeypatch, payload, needle):
    _post_returns(monkeypatch, 200, payload)
    with pytest.raises(gi.ImageRejected, match=needle):
        await gi.generate_via_gemini(model=MODEL, request=REQ, api_key="k")


@pytest.mark.parametrize("payload", [
    _reply(parts=[{"text": "no"}]),
    {"promptFeedback": {"blockReason": "SAFETY"},
     "usageMetadata": {"promptTokenCount": 544, "candidatesTokenCount": 1429}},
], ids=["no-image", "blocked"])
async def test_a_reply_without_an_image_carries_the_reported_usage(monkeypatch, payload):
    _post_returns(monkeypatch, 200, payload)
    with pytest.raises(gi.ImageRejected) as e:
        await gi.generate_via_gemini(model=MODEL, request=REQ, api_key="k")
    billed = billed_usage_of(e.value)
    assert (billed["tokens_in"], billed["tokens_out"]) == (544, 1429)
    assert billed["cost_usd"] == pytest.approx(gi.image_cost(MODEL, 544, 1429))


@pytest.mark.parametrize("model", [MODEL, gi.NANO_BANANA_3])
async def test_a_reply_without_an_image_never_assumes_image_tokens(monkeypatch, model):
    """Only what Google counted: the size table stands in for a RETURNED image only."""
    _post_returns(monkeypatch, 200, {"usageMetadata": {"promptTokenCount": 100}})
    with pytest.raises(gi.ImageRejected) as e:
        await gi.generate_via_gemini(model=model, request=REQ, api_key="k")
    billed = billed_usage_of(e.value)
    assert (billed["tokens_in"], billed["tokens_out"]) == (100, 0)
    assert billed["cost_usd"] == pytest.approx(gi.image_cost(model, 100, 0))


@pytest.mark.parametrize("usage", [None, {}, {"promptTokenCount": 0}])
async def test_a_reply_without_an_image_or_usage_bills_nothing(monkeypatch, usage):
    _post_returns(monkeypatch, 200, {"candidates": [], "usageMetadata": usage})
    with pytest.raises(gi.ImageRejected) as e:
        await gi.generate_via_gemini(model=MODEL, request=REQ, api_key="k")
    assert billed_usage_of(e.value) is None

async def test_http_errors(monkeypatch):
    _post_returns(monkeypatch, 400, "bad aspect")
    with pytest.raises(gi.ImageRejected):
        await gi.generate_via_gemini(model=MODEL, request=REQ, api_key="k")
    _post_returns(monkeypatch, 429, "quota")
    with pytest.raises(RuntimeError) as e:
        await gi.generate_via_gemini(model=MODEL, request=REQ, api_key="k")
    assert classify_provider_error(e.value, "gemini") == "rate_limit"
    _post_returns(monkeypatch, 0, exc=httpx.ReadTimeout("slow"))
    with pytest.raises(RuntimeError, match="gave up") as e:
        await gi.generate_via_gemini(model=MODEL, request=REQ, api_key="k")
    assert not isinstance(e.value, TimeoutError)
    _post_returns(monkeypatch, 0, exc=httpx.ConnectError("down"))
    with pytest.raises(RuntimeError, match="unreachable"):
        await gi.generate_via_gemini(model=MODEL, request=REQ, api_key="k")


async def test_transport_class_delegates(monkeypatch):
    _post_returns(monkeypatch, 200, _reply())
    image, _ = await gi.GeminiImageTransport().generate_image(model=MODEL, request=REQ,
                                                              api_key="k")
    assert image == JPEG


# ─── service ─────────────────────────────────────────────────────────────


def _paid_key(kid=1):
    return SimpleNamespace(id=kid, label=f"paid{kid}", tier="paid", provider="gemini",
                           token_encrypted="x")


def _meta(cost=0.086):
    return {"model": MODEL, "model_served": None, "mime_type": "image/jpeg",
            "tokens_in": 544, "tokens_out": 1429, "cost_usd": cost, "latency_ms": 8400}


def _wire(monkeypatch, *, picks, gen, reserve=None):
    calls = {"pick": []}

    async def fake_pick(provider, scope, **kw):
        calls["pick"].append({"provider": provider, "scope": scope, **kw})
        i = len(calls["pick"]) - 1
        return picks[i] if i < len(picks) else None

    monkeypatch.setattr(svc, "pick_and_reserve", fake_pick)
    monkeypatch.setattr(svc, "generate_image", gen)
    monkeypatch.setattr("aibroker.services.attempt.decrypt", lambda tok: "plain")
    monkeypatch.setattr("aibroker.services.attempt.reserve_cost",
                        reserve or AsyncMock(return_value=None))
    monkeypatch.setattr("aibroker.services.attempt.release_cost", AsyncMock(return_value=None))
    monkeypatch.setattr("aibroker.services.attempt._penalize", AsyncMock(return_value="error"))
    monkeypatch.setattr("aibroker.services.attempt._record_error", AsyncMock(return_value=None))
    monkeypatch.setattr("aibroker.services.attempt.record_usage", AsyncMock(return_value=77))
    return calls


async def _run(**kw):
    return await svc.run_image(**({"project": PROJECT, "request": REQ, "model": None,
                                   "workflow": "sim-photo"} | kw))


async def test_only_paid_keys_with_the_image_scope_are_asked_for(monkeypatch):
    gen = AsyncMock(return_value=(JPEG, _meta()))
    calls = _wire(monkeypatch, picks=[_paid_key()], gen=gen)
    out = await _run()
    pick = calls["pick"][0]
    assert (pick["provider"], pick["scope"], pick["require_tier"]) == ("gemini", "llm:image", "paid")
    assert pick["models"] == [MODEL]
    assert base64.b64decode(out.text) == JPEG
    assert (out.mime_type, out.cost_usd, out.request_id) == ("image/jpeg", 0.086, 77)


async def test_pinned_model_is_resolved_through_the_catalog(monkeypatch):
    gen = AsyncMock(return_value=(JPEG, _meta()))
    calls = _wire(monkeypatch, picks=[_paid_key()], gen=gen)
    out = await _run(model="gemini-3-pro-image")
    assert out.model == "gemini/gemini-3-pro-image"
    assert calls["pick"][0]["models"] == ["gemini/gemini-3-pro-image"]


async def test_rotation_failure_rejection_and_no_key(monkeypatch):
    gen = AsyncMock(side_effect=[RuntimeError("gemini-image HTTP 500: x"), (JPEG, _meta())])
    _wire(monkeypatch, picks=[_paid_key(1), _paid_key(2)], gen=gen)
    assert (await _run()).key_label == "paid2"

    _wire(monkeypatch, picks=[_paid_key(1)], gen=AsyncMock(side_effect=RuntimeError("HTTP 500")))
    with pytest.raises(svc.ImageFailed):
        await _run()

    refused = AsyncMock(side_effect=gi.ImageRejected("blocked"))
    _wire(monkeypatch, picks=[_paid_key(1), _paid_key(2)], gen=refused)
    with pytest.raises(gi.ImageRejected):
        await _run()
    assert refused.await_count == 1

    _wire(monkeypatch, picks=[], gen=AsyncMock())
    assert await _run() is None


def _bad_key_body(message: str) -> dict:
    # The reason code sits past the adapter's truncation point, as in a long real body.
    return {"error": {"code": 400, "message": message, "status": "INVALID_ARGUMENT",
                      "details": [{"@type": "x" * 400},
                                  {"reason": "API_KEY_INVALID"}]}}


@pytest.mark.parametrize("message", [
    "API key expired. Please renew the API key.",
    "API key not valid. Please pass a valid API key.",
    "Request had a bad credential.",                    # only the reason code says so
])
async def test_a_bad_key_400_is_not_a_refusal_of_the_request(monkeypatch, message):
    _post_returns(monkeypatch, 400, _bad_key_body(message))
    with pytest.raises(RuntimeError) as e:
        await gi.generate_via_gemini(model=MODEL, request=REQ, api_key="k")
    assert classify_provider_error(e.value, "gemini") == "auth"


@pytest.mark.parametrize("body", [
    "API key expired, reason API_KEY_INVALID",                              # not JSON
    {"error": {"code": 400, "message": "API key expired. Please renew the API key."}},
    {"error": {"code": 400, "message": '"reason": "API_KEY_INVALID"'}},
    {"error": {"code": 400, "details": [{"reason": "OTHER", "note": "API_KEY_INVALID"}]}},
    {"error": {"code": 400, "details": "API_KEY_INVALID"}},
    {"error": "API_KEY_INVALID"},
    ["API_KEY_INVALID"],
], ids=["text", "message", "quoted-reason", "other-reason", "odd-details", "odd-error", "list"])
async def test_only_a_structured_reason_makes_a_400_a_bad_key(monkeypatch, body):
    async def fake(url, api_key, payload, timeout):
        req = httpx.Request("POST", url)
        if isinstance(body, str):
            return httpx.Response(400, text=body, request=req)
        return httpx.Response(400, json=body, request=req)
    monkeypatch.setattr(gi, "_post_gemini_image", fake)
    with pytest.raises(gi.ImageRejected) as e:
        await gi.generate_via_gemini(model=MODEL, request=REQ, api_key="k")
    assert classify_provider_error(e.value, "gemini") == "error"


def _by_key(monkeypatch, replies):
    """Real transport; `replies` are (status, json) per call."""
    seen = []

    async def fake(url, api_key, body, timeout):
        status, payload = replies[len(seen)]
        seen.append(api_key)
        return httpx.Response(status, json=payload, request=httpx.Request("POST", url))
    monkeypatch.setattr(gi, "_post_gemini_image", fake)
    return seen


async def test_image_lane_takes_the_next_key_after_a_bad_key_400(monkeypatch):
    seen = _by_key(monkeypatch, [
        (400, _bad_key_body("API key expired. Please renew the API key.")), (200, _reply())])
    _wire(monkeypatch, picks=[_paid_key(1), _paid_key(2)],
          gen=gi.GeminiImageTransport().generate_image)
    penalize = AsyncMock(return_value="auth")
    monkeypatch.setattr("aibroker.services.attempt._penalize", penalize)
    assert (await _run()).key_label == "paid2"
    assert len(seen) == 2
    key, exc = penalize.await_args.args
    assert key.id == 1 and classify_provider_error(exc, "gemini") == "auth"


@pytest.mark.parametrize("reply", [
    (400, {"error": {"code": 400, "message": "Unsupported prompt", "status": "INVALID_ARGUMENT"}}),
    (200, {"promptFeedback": {"blockReason": "SAFETY"}}),
    # Neither Google's refusal text nor the model's own words are a verdict on the key.
    (400, {"error": {"code": 400, "message": "Cannot draw 'API key not valid' / API_KEY_INVALID",
                     "status": "INVALID_ARGUMENT"}}),
    (200, _reply(parts=[{"text": "I can't draw 'API key expired' (error 403)"}])),
], ids=["http-400", "blocked", "400-quoting-key-words", "model-text"])
async def test_a_refused_prompt_ends_at_once_without_touching_the_key(monkeypatch, reply):
    seen = _by_key(monkeypatch, [reply, (200, _reply())])
    _wire(monkeypatch, picks=[_paid_key(1), _paid_key(2)],
          gen=gi.GeminiImageTransport().generate_image)
    kinds = []

    async def penalize(key, exc, **kw):
        kinds.append(classify_provider_error(exc, key.provider))
        return kinds[-1]
    monkeypatch.setattr("aibroker.services.attempt._penalize", penalize)
    with pytest.raises(gi.ImageRejected):
        await _run()
    assert len(seen) == 1
    assert set(kinds) <= {"error"}      # "error" neither cools nor kills a key


async def test_spent_cap_is_reported_without_calling_the_provider(monkeypatch):
    provider = AsyncMock()

    async def blocked(**kw):
        raise CostGuardError("project", 1.0, 1.0, 0.1)
    _wire(monkeypatch, picks=[_paid_key()], gen=provider, reserve=blocked)
    assert isinstance(await _run(), _BudgetExhausted)
    provider.assert_not_awaited()


# ─── a paid call that ran out of time may still be billed ────────────────


@pytest.mark.parametrize("exc", [httpx.ReadTimeout("slow"), httpx.WriteTimeout("slow")],
                         ids=["read", "write"])
async def test_a_render_that_ran_out_of_time_may_still_be_billed(monkeypatch, exc):
    _post_returns(monkeypatch, 0, exc=exc)
    with pytest.raises(gi.ImageTimedOut, match="gave up") as e:
        await gi.generate_via_gemini(model=MODEL, request=REQ, api_key="k")
    assert e.value.may_still_bill
    assert not is_timeout(e.value)      # a slow render never cools the key


@pytest.mark.parametrize("exc", [httpx.ConnectTimeout("no route"), httpx.PoolTimeout("busy")],
                         ids=["connect", "pool"])
async def test_a_request_that_never_left_is_an_ordinary_error(monkeypatch, exc):
    _post_returns(monkeypatch, 0, exc=exc)
    with pytest.raises(RuntimeError, match="unreachable") as e:
        await gi.generate_via_gemini(model=MODEL, request=REQ, api_key="k")
    assert not isinstance(e.value, gi.ImageTimedOut)


async def test_a_paid_timeout_asks_no_other_key(monkeypatch):
    gen = AsyncMock(side_effect=[RuntimeError("gemini-image HTTP 429: quota"),
                                 gi.ImageTimedOut("gemini-image gave up after 5s"),
                                 (JPEG, _meta())])
    calls = _wire(monkeypatch, picks=[_paid_key(1), _paid_key(2), _paid_key(3)], gen=gen)
    with pytest.raises(svc.ImagePaidTimeout, match="provider gemini"):
        await _run()
    assert (gen.await_count, len(calls["pick"])) == (2, 2)


async def test_a_timeout_on_a_free_key_keeps_rotating(monkeypatch):
    free = _paid_key(1)
    free.tier = "free"
    gen = AsyncMock(side_effect=[gi.ImageTimedOut("gemini-image gave up after 5s"),
                                 (JPEG, _meta())])
    _wire(monkeypatch, picks=[free, _paid_key(2)], gen=gen)
    assert (await _run()).key_label == "paid2"


async def test_a_connect_timeout_on_a_paid_key_keeps_rotating(monkeypatch):
    seen = []

    async def fake(url, api_key, body, timeout):
        seen.append(api_key)
        if len(seen) == 1:
            raise httpx.ConnectTimeout("no route")
        return httpx.Response(200, json=_reply(), request=httpx.Request("POST", url))
    monkeypatch.setattr(gi, "_post_gemini_image", fake)
    _wire(monkeypatch, picks=[_paid_key(1), _paid_key(2)],
          gen=gi.GeminiImageTransport().generate_image)
    assert (await _run()).key_label == "paid2"
    assert len(seen) == 2


def test_job_payload_round_trips():
    assert svc.image_request_from_job(svc.image_job_payload(REQ)) == REQ
    bare = gi.ImageRequest(prompt="p")
    assert svc.image_request_from_job(svc.image_job_payload(bare)) == bare
    with pytest.raises(KeyError):
        svc.image_request_from_job({"references": []})


def test_an_image_job_is_retried_far_less_than_a_chat_job():
    from aibroker.services import job_queue
    assert job_queue._max_retries_for("image") == svc.IMAGE_MAX_RETRIES < job_queue._MAX_RETRIES
    assert job_queue._max_retries_for("chat:fast") is None


async def test_job_runner_rebuilds_the_request(monkeypatch):
    from aibroker.services import job_queue
    run = AsyncMock(return_value="outcome")
    monkeypatch.setattr(job_queue, "run_image", run)
    req = {"image": svc.image_job_payload(REQ), "model": "gemini-3-pro-image", "workflow": "w"}
    assert await job_queue._run_image_job(PROJECT, req) == "outcome"
    kw = run.await_args.kwargs
    assert (kw["request"], kw["model"], kw["workflow"]) == (REQ, "gemini-3-pro-image", "w")


# ─── route ───────────────────────────────────────────────────────────────


def _post(plain, body, **headers):
    return client.post("/v1/images/jobs", headers={"X-Project-Key": plain, **headers}, json=body)


def _ref(raw=None, **kw):
    return {"image_base64": base64.b64encode(raw or _png()).decode(), **kw}


async def test_route_requires_the_image_scope():
    plain, _ = await _make_project(["llm:vision", "llm:video"])
    with patch("aibroker.routes.images.submit_job_ex", AsyncMock()) as submit:
        r = _post(plain, {"prompt": "hi"})
    assert r.status_code == 403 and "llm:image" in r.json()["detail"]
    submit.assert_not_awaited()


@pytest.mark.parametrize("body", [
    {"prompt": ""}, {"prompt": "  "}, {"prompt": "x" * 8001},
    {"prompt": "hi", "aspect_ratio": "7:3"}, {"prompt": "hi", "image_size": "8K"},
    {"prompt": "hi", "references": [{"image_base64": "aGk="}] * 9},
    {"prompt": "hi", "references": [{"image_base64": "aGk=", "mime": "image/gif"}]},
    {"prompt": "hi", "labels": {"bad key!": "v"}},
])
async def test_route_rejects_invalid_requests_with_422(body):
    plain, _ = await _make_project(["llm:image"])
    with patch("aibroker.routes.images.submit_job_ex", AsyncMock()) as submit:
        r = _post(plain, body)
    assert r.status_code == 422, r.text
    submit.assert_not_awaited()


@pytest.mark.parametrize(("body", "needle"), [
    ({"prompt": "hi", "model": "gemini-3.5-flash"}, "does not serve image"),
    ({"prompt": "hi", "model": "gemini-nano-banana-3", "image_size": "4K"}, "1K or 2K"),
    ({"prompt": "hi", "references": [{"image_base64": "not base64 !!"}]}, "not valid base64"),
    ({"prompt": "hi", "references": [_ref(b"plain text")]}, "not a decodable image"),
    ({"prompt": "hi", "references": [_ref(_png(fmt="GIF"))]}, "accepted: JPEG, PNG, WebP"),
    ({"prompt": "hi", "references": [_ref(b"x" * (images.IMAGE_MAX_REFERENCE_BYTES + 10))]},
     "exceeds 7 MB"),
    ({"prompt": "hi", "references": [_ref(_png() + b"x" * (6 * 1024 * 1024))] * 4}, "in total"),
])
async def test_route_rejects_a_wrong_model_or_reference_with_400(body, needle):
    plain, _ = await _make_project(["llm:image"])
    with patch("aibroker.routes.images.submit_job_ex", AsyncMock()) as submit:
        r = _post(plain, body)
    assert r.status_code == 400, r.text
    assert needle in r.json()["detail"]
    submit.assert_not_awaited()


async def test_route_enqueues_an_image_job_and_returns_its_poll_url():
    plain, _ = await _make_project(["llm:image"])
    a, b = _png(), _png((0, 0, 200), "WEBP")
    outcome = SimpleNamespace(job_id=612, replayed=False)
    with patch("aibroker.routes.images.submit_job_ex", AsyncMock(return_value=outcome)) as submit:
        r = _post(plain, {"prompt": "Марина у окна", "aspect_ratio": "3:4",
                          "references": [_ref(a), {"image_base64": "data:image/webp;base64,"
                                                   + base64.b64encode(b).decode()}],
                          "workflow": "sim", "labels": {"chat": "42"},
                          "priority": "interactive"},
                  **{"Idempotency-Key": "photo-42-1"})
    assert r.status_code == 202, r.text
    assert r.json() == {"job_id": 612, "status": "pending", "poll_url": "/v1/jobs/612",
                        "poll_after_s": 5, "trace_id": None, "labels": {"chat": "42"}}
    kw = submit.await_args.kwargs
    assert (kw["capability"], kw["model"], kw["workflow"]) == ("image", None, "sim")
    assert kw["idempotency_key"] == "photo-42-1"
    payload = kw["extra"]["image"]
    assert [r["mime"] for r in payload["references"]] == ["image/png", "image/webp"]
    assert (payload["aspect_ratio"], payload["image_size"]) == ("3:4", "1K")


async def test_route_replays_an_idempotent_submit():
    plain, _ = await _make_project(["llm:image"])
    outcome = SimpleNamespace(job_id=613, replayed=True)
    replay = AsyncMock(return_value=proxy.JSONResponse({"job_id": 613}))
    with patch("aibroker.routes.images.submit_job_ex", AsyncMock(return_value=outcome)), \
            patch("aibroker.routes.images._replay", replay):
        r = _post(plain, {"prompt": "hi"}, **{"Idempotency-Key": "k1"})
    assert r.status_code == 200 and r.json() == {"job_id": 613}


async def test_route_rejects_a_bad_idempotency_key():
    plain, _ = await _make_project(["llm:image"])
    r = _post(plain, {"prompt": "hi"}, **{"Idempotency-Key": "bad key!"})
    assert r.status_code == 422


def _row(capability: str, text: str):
    from datetime import datetime
    now = datetime(2026, 11, 21, 12, 0, 0)
    return SimpleNamespace(
        id=9, status="done", capability=capability, request={}, result_text=text,
        result_meta={"provider": "gemini", "model": MODEL, "cost_usd": 0.086,
                     "mime_type": "image/jpeg"},
        error_message=None, trace_id=None, labels=None, priority=None,
        created_at=now, started_at=now, completed_at=now, run_after=None)


def test_poll_returns_a_finished_image_as_image_base64_not_text():
    img = base64.b64encode(JPEG).decode()
    done = proxy._job_response(_row("image", img))
    assert done.status == "done" and done.text is None and done.video_base64 is None
    assert (done.image_base64, done.mime_type) == (img, "image/jpeg")
    assert done.cost_usd == pytest.approx(0.086)
