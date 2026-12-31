"""LLM proxy mode — broker calls the provider with its key, returns the response.

Endpoint: POST /v1/jobs?capability=chat:fast (async chat; POST /v1/chat is a 410)
Endpoint: POST /v1/embed?provider=voyage

Thin layer: authenticate, gate on the capability's scope, delegate to
services.llm_service, shape the response. All orchestration lives in the service.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import math
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    File,
    Header,
    HTTPException,
    Path,
    Query,
    Response,
    UploadFile,
    status,
)
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool, field_validator, model_validator

from aibroker import stepan_public
from aibroker.agent import opencode_qa
from aibroker.agent.accounts import pick_account
from aibroker.agent.auth_health import codex_auth_available
from aibroker.agent.client_tools import (
    MAX_RESULT_BYTES,
    ClientToolConflict,
    is_waiting,
    submit_result,
)
from aibroker.agent.constants import AGENT_SCOPE, AgentProjectNotAllowed, project_allowed
from aibroker.agent.job_files import live_files as resolve_live_files
from aibroker.agent.job_status import error_code, job_timing, pending_detail
from aibroker.agent.offered_models import current_offers
from aibroker.agent.policy import AgentPolicyViolation, policy_for, policy_violation
from aibroker.agent.rpc import wake_worker
from aibroker.agent.runs import RunRejected, create_run, served_model_meta
from aibroker.agent.subscription_input import subscription_messages
from aibroker.agent.subscription_job import (
    json_schema_problem,
    live_files,
    prompt_for_messages,
)
from aibroker.auth import ProjectCtx, StepanTextCtx, require_project
from aibroker.config import get_settings
from aibroker.providers import catalog
from aibroker.providers.catalog import UnknownModel
from aibroker.providers.cost import bills_on_free_key
from aibroker.providers.decisions import DecisionRequestInvalid, validate_questions
from aibroker.providers.elevenlabs_tts import is_elevenlabs_pin, valid_elevenlabs_voice
from aibroker.providers.gemini_tts import is_replicated_voice
from aibroker.providers.gemini_video import VIDEO_MAX_S, VIDEO_MIN_S, VideoRequest
from aibroker.providers.job_contract import (
    DEFAULT_MAX_TOKENS,
    DEFAULT_TEMPERATURE,
    JOB_CAPABILITIES,
    JOB_MAX_TOKENS_MAX,
    JOB_MAX_TOKENS_MIN,
    JOB_TEMPERATURE_MAX,
    JOB_TEMPERATURE_MIN,
    subscription_prompt_problem,
    subscription_request_problem,
    text_only_problem,
)
from aibroker.providers.media_inputs import has_image, media_kinds
from aibroker.providers.provider_specs.heygen import HEYGEN_MODEL, HEYGEN_SCOPE
from aibroker.providers.registry import paid_providers, reads_media
from aibroker.providers.subscriptions import (
    NIGHTLY_MODELS,
    NIGHTLY_QUEUE,
    PROVIDERS,
    VIDEO_QUEUE,
    subscription_model,
    subscription_tools_accepted,
)
from aibroker.providers.vivix import VIVIX_VIDEO_IDS
from aibroker.providers.vivix_inputs import NamedVivixRequest, VivixJobRequest
from aibroker.routes.jobs_control import idempotency_conflict, known_job_id
from aibroker.routes.queue_refusal import QUEUE_ABSENT, QUEUES_OFF, QueueRefused
from aibroker.routing import chain_for, pin_chain_for, scope_for
from aibroker.routing.chains import TEXT_ONLY_CAPABILITIES, speech_pin_providers
from aibroker.routing.key_tier import SUBSCRIPTION_ONLY, JobKeyTier, KeyTier, paid_lane
from aibroker.routing.queues import (
    NAME_RE,
    NIGHTLY,
    SUBSCRIPTION_PROVIDERS,
    QueueStep,
    QueueVersion,
    on_lane,
    video_queue_eligible,
)
from aibroker.services import (
    job_wait,
    route_queues,
    speech_jobs,
    subscription_chain,
    subscription_only,
    transcription_jobs,
    vivix_runtime,
)
from aibroker.services.deep_jobs import (
    AUDIO_FIELD,
    PRIORITY_BATCH,
    VIDEO_MCP_WORKFLOW,
    VIDEO_ROUTE_FIELD,
    IdempotencyConflict,
    build_request,
    get_job,
    get_jobs,
    keyed_payload_hash,
    next_poll_after_s,
    payload_hash,
    priority_name,
    resolve_priority,
    submit_deep_job,
    submit_job,
    submit_job_ex,
)
from aibroker.services.job_meta import check_labels, check_token, resolve_trace_id
from aibroker.services.llm_service import (
    DecisionFailed,
    EmbedFailed,
    EmbedRequestInvalid,
    TranscribeFailed,
    run_decision,
    run_embed,
    run_transcribe,
)
from aibroker.services.project_usage import Bucket, default_range, project_usage
from aibroker.services.request_cap import RequestCapExhausted, admit_request
from aibroker.services.speech_service import SpeechFailed, run_speech
from aibroker.services.tool_contract import ToolDefinition, tool_model_provider, validate_choice
from aibroker.services.video_frames import video_messages
from aibroker.services.video_service import VIDEO_FIELD, video_job_payload, video_route_meta
from aibroker.services.vision_payload import inline_image_problem, inline_media_problem
from aibroker.services.vivix_jobs import VivixDisabled
from aibroker.services.vivix_jobs import submit as submit_vivix
from aibroker.telemetry.request_context import REQUEST_ID_HEADER, job_request_id

# Capabilities the generic /v1/jobs endpoint serves — everything run_chat
# handles, i.e. everything whose payload is chat messages. embed is
# sync-only (fast, no held-connection problem to solve). TRANSCRIPTION is
# async too, but through its own multipart route (/v1/transcribe/jobs) since
# its payload is an audio file, not messages — it is polled via the same
# GET /v1/jobs/{id}. chat:deep is the one capability that is async-ONLY.
_JOB_CAPABILITIES = JOB_CAPABILITIES

router = APIRouter(tags=["proxy"])

log = logging.getLogger(__name__)


# ─── Schemas ────────────────────────────────────────────────────────────────


class ChatMessage(BaseModel):
    role: str
    # str for plain text; list[dict] for OpenAI-style multimodal content
    # blocks (e.g. [{"type":"text",...}, {"type":"image_url",...}]). LiteLLM
    # passes both shapes through to vision-capable models natively.
    content: str | list[dict[str, Any]] | None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None

    @model_validator(mode="after")
    def valid_tool_message(self) -> ChatMessage:
        if self.content is None and not (self.role == "assistant" and self.tool_calls):
            raise ValueError("null content requires assistant tool_calls")
        if self.tool_calls and self.role != "assistant":
            raise ValueError("tool_calls require assistant role")
        if self.role == "tool" and not self.tool_call_id:
            raise ValueError("tool message requires tool_call_id")
        if self.tool_call_id and self.role != "tool":
            raise ValueError("tool_call_id requires tool role")
        return self


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1)
    model: str | None = Field(None, description="override provider's default model")
    # Bounded (2026-07-16): an oversized max_tokens inflates the cost-guard's
    # worst-case reservation estimate (est_tokens × max_tokens pricing) and
    # silently knocks every capped paid key out of the chain — the paid tail
    # vanishes and the request 503s with keys sitting idle. 16384 covers every
    # real caller; temperature beyond [0, 2] is rejected by providers anyway.
    max_tokens: int = Field(DEFAULT_MAX_TOKENS, ge=JOB_MAX_TOKENS_MIN, le=JOB_MAX_TOKENS_MAX)
    temperature: float = Field(DEFAULT_TEMPERATURE, ge=JOB_TEMPERATURE_MIN,
                               le=JOB_TEMPERATURE_MAX)
    response_format: dict[str, Any] | None = None
    workflow: str | None = None
    tools: list[ToolDefinition] | None = Field(None, min_length=1, max_length=32)
    tool_choice: str | dict[str, Any] | None = None
    # Subscription client tools only: output tools whose caller result may end the job
    # (POST /tool-results with `terminal: true`) instead of starting another model turn.
    terminal_tools: list[str] | None = Field(None, min_length=1, max_length=32)
    stream: bool | None = None
    # Codex subscription jobs only, no `tools`: the CLI runs with its command tools disabled
    # (image generation stays on), so the model cannot write files through a shell.
    no_shell: bool = False
    # Subscription models only: keep the job on the pinned provider even when its account is
    # out of quota (no quota failover, agent/failover.py). 400 with an API model.
    strict_provider: bool = False
    # Key tier for this request (docs/api.md "Key tier"): "auto" keeps the free-first walk,
    # "paid" uses only paid keys from the first attempt, "free" only free keys. Ignored by
    # subscription models. "subscription": no API key at all, only claude-sub / codex-sub models.
    key_tier: JobKeyTier = "auto"
    # With key_tier "subscription": the exact catalog ids that may serve the job.
    subscription_models: list[str] | None = Field(None, min_length=1, max_length=16)
    # Nothing billed may answer (docs/api.md "Key tier"): subscription steps of the lane or queue
    # run as usual, everything after them only on keys of tier `free`. Not with a subscription pin.
    no_paid: bool = False
    # Client correlation (docs/api.md): stored on the job, echoed on submit and every poll, never
    # part of the payload hash. `trace_id` may also arrive as the X-Trace-Id header (body wins).
    trace_id: str | None = None
    labels: dict[str, str] | None = None
    # Claim order (docs/api.md): `interactive` jobs are claimed before `batch` ones. Absent = batch,
    # except labels.workflow == "orchestra:mascot-chat" (interactive). Never part of the payload hash.
    priority: Literal["interactive", "batch"] | None = None

    @field_validator("trace_id")
    @classmethod
    def valid_trace_id(_cls, value: str | None) -> str | None:
        return None if value is None else check_token(value, "trace_id")

    @field_validator("labels")
    @classmethod
    def valid_labels(_cls, value: dict[str, str] | None) -> dict[str, str] | None:
        return check_labels(value)

    @model_validator(mode="before")
    @classmethod
    def known_fields_only(cls, data: Any) -> Any:
        """Other requests ignore unknown fields; a misspelled restriction must not pass silently."""
        if (isinstance(data, dict) and data.get("key_tier") == SUBSCRIPTION_ONLY
                and (unknown := sorted(str(k) for k in data.keys() - cls.model_fields.keys()))):
            raise ValueError(f"key_tier 'subscription' refuses unknown fields: {unknown}")
        return data

    @model_validator(mode="after")
    def valid_subscription_only(self) -> ChatRequest:
        if self.key_tier != SUBSCRIPTION_ONLY:
            if self.subscription_models is not None:
                raise ValueError("subscription_models needs key_tier 'subscription'")
            return self
        if self.model is not None and subscription_model(self.model) is None:
            raise ValueError("key_tier 'subscription' excludes an API model")
        if self.subscription_models is not None:
            subscription_only.check_models(self.subscription_models)
            if self.model is not None and self.model not in self.subscription_models:
                raise ValueError("model is not in subscription_models")
        return self

    @model_validator(mode="after")
    def valid_no_paid(self) -> ChatRequest:
        if self.no_paid and self.key_tier == "paid":
            raise ValueError("no_paid excludes key_tier 'paid'")
        return self

    @model_validator(mode="after")
    def valid_tools(self) -> ChatRequest:
        if self.tools:
            if subscription_model(self.model) is None:
                tool_model_provider(self.model)
            if self.response_format:
                raise ValueError("tools and response_format are mutually exclusive")
            validate_choice([tool.model_dump(exclude_none=True) for tool in self.tools],
                            self.tool_choice)
        elif self.tool_choice is not None:
            raise ValueError("tool_choice requires tools")
        if self.terminal_tools is not None:
            names = {tool.function.name for tool in self.tools or []}
            if (not self.tools or subscription_model(self.model) is None
                    or len(set(self.terminal_tools)) != len(self.terminal_tools)
                    or not set(self.terminal_tools) <= names):
                raise ValueError("terminal_tools must name declared tools of a subscription job")
        pending: set[str] = set()
        seen: set[str] = set()
        for message in self.messages:
            if message.role == "tool":
                if message.tool_call_id is None or message.tool_call_id not in pending:
                    raise ValueError("tool result must match an outstanding call")
                pending.remove(message.tool_call_id)
            else:
                if pending:
                    raise ValueError("all tool results must precede the next message")
                for call in message.tool_calls or []:
                    call_id = call.get("id")
                    function = call.get("function")
                    if (not isinstance(call_id, str) or not call_id or call_id in seen
                            or call.get("type") != "function" or not isinstance(function, dict)
                            or not isinstance(function.get("name"), str)
                            or not isinstance(function.get("arguments"), str)):
                        raise ValueError("invalid assistant tool-call history")
                    pending.add(call_id)
                    seen.add(call_id)
        if pending:
            raise ValueError("missing tool results")
        return self


class EmbedRequest(BaseModel):
    input: list[str] = Field(min_length=1, max_length=128)
    model: str | None = None
    workflow: str | None = None


def _served_tier(value: object) -> Literal["free", "trial", "paid"] | None:
    if value == "free":
        return "free"
    if value == "trial":
        return "trial"
    if value == "paid":
        return "paid"
    return None


class EmbedResponse(BaseModel):
    key_tier: Literal["free", "trial", "paid"] | None = None
    embeddings: list[list[float]]
    provider: str
    model: str
    model_served: str | None = None
    tokens_in: int
    cost_usd: float
    latency_ms: int
    key_label: str
    request_id: int = Field(description="usage_log.id for this call.")


# ─── Helpers ────────────────────────────────────────────────────────────────


class DecisionRequest(BaseModel):
    # The text to judge. 32k-token model context; the cap here is in chars and
    # generous — the provider rejects past-context input itself.
    state: str = Field(min_length=1, max_length=120_000)
    # {name: {"type": "choice"|"score"|"noul", "instructions": ..., "criteria": ...}}
    # — shapes validated in providers/decisions.validate_questions.
    questions: dict[str, dict[str, Any]] = Field(min_length=1, max_length=64)
    model: str | None = None
    workflow: str | None = None


class DecisionResponse(BaseModel):
    answers: dict[str, Any]
    provider: str
    model: str
    model_served: str | None = None
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: int
    key_label: str
    request_id: int = Field(description="usage_log.id for this call.")


def _require_capability_scope(ctx: ProjectCtx, scope: str) -> None:
    if not ctx.has_scope(scope):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"project lacks scope: {scope}")


def _validate_pin(model: str | None, capability: str, chain: list[str] | None = None) -> None:
    """A pinned model must exist in the catalog and serve the capability: a typo
    is a 400 with suggestions HERE, not a job that burns eight retries."""
    if not model:
        return
    try:
        catalog.resolve_pin(model, capability,
                            chain if chain is not None else pin_chain_for(capability))
    except UnknownModel as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e


def _validate_media_pin(model: str | None, capability: str,
                        messages: list[dict[str, Any]]) -> None:
    """A pinned model must read the request's inline video / PDF (Gemini models list
    them in GET /v1/models `modalities`): 400 here, not a job that can never run."""
    media = media_kinds(messages)
    if not model or not media:
        return
    targets = catalog.resolve_pin(model, capability, pin_chain_for(capability))
    if not any(reads_media(t.model, media) for t in targets):
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"model {model!r} does not read inline {'/'.join(sorted(media))}; "
                            "pin a model whose GET /v1/models modalities list it")


class ModelsResponse(BaseModel):
    object: str = "list"
    data: list[dict[str, Any]]


# ─── Endpoints ──────────────────────────────────────────────────────────────


@router.post("/chat")
async def chat_removed(capability: str = Query("chat:fast")) -> None:
    """Sync chat was removed (2026-07-10) — the broker is async-only for chat.
    A slow/oversubscribed provider could 504 a synchronous call before the
    fallback chain finished; the async job queue has no such ceiling and
    exhaustively rotates keys. Kept as a `410 Gone` with a migration hint so a
    caller still on the old endpoint gets a clear signal, not a bare 404.

    (embed/transcribe stay synchronous — they're fast and never hit the proxy
    read-timeout that async solves; see docs/api.md.)"""
    raise HTTPException(
        status.HTTP_410_GONE,
        f"sync /v1/chat is removed — POST /v1/jobs?capability={capability} to "
        "submit, GET /v1/jobs/{job_id} to poll (see docs/api.md).",
    )


@router.post("/embed", response_model=EmbedResponse)
async def embed_endpoint(
    body: EmbedRequest,
    provider: str = Query("voyage"),
    ctx: ProjectCtx = Depends(require_project),
) -> EmbedResponse:
    _require_capability_scope(ctx, scope_for("embedding"))
    _validate_pin(body.model, "embedding", [provider])
    await admit_request(ctx.project)

    try:
        outcome = await run_embed(
            project=ctx.project, provider=provider,
            inputs=body.input, model=body.model, workflow=body.workflow,
        )
    except EmbedRequestInvalid as e:
        raise HTTPException(400, str(e)) from e
    except EmbedFailed as e:
        raise HTTPException(502, f"embed failed: {e}") from e
    if outcome is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"no embedding key available for provider={provider}",
        )
    return EmbedResponse(
        embeddings=outcome.embeddings, provider=outcome.provider, model=outcome.model,
        key_tier=_served_tier(outcome.key_tier),
        model_served=outcome.model_served,
        tokens_in=outcome.tokens_in, cost_usd=outcome.cost_usd,
        latency_ms=outcome.latency_ms, key_label=outcome.key_label,
        request_id=outcome.request_id,
    )


@router.post("/decisions", response_model=DecisionResponse)
async def decisions_endpoint(
    body: DecisionRequest,
    ctx: ProjectCtx = Depends(require_project),
) -> DecisionResponse:
    """Typed decisions (choice / score / yes-no) — synchronous, like /v1/embed.

    Sync on purpose: a decision answers in ~0.4s (p90 0.46s measured on 120
    real calls), so there is no held-connection problem that /v1/jobs exists
    to solve for multi-second chat completions."""
    _require_capability_scope(ctx, scope_for("decision"))
    try:
        validate_questions(body.questions)
    except DecisionRequestInvalid as e:
        raise HTTPException(422, str(e)) from e
    _validate_pin(body.model, "decision", ["openrouter"])
    await admit_request(ctx.project)
    try:
        outcome = await run_decision(
            project=ctx.project, state=body.state, questions=body.questions,
            model=body.model, workflow=body.workflow,
        )
    except DecisionFailed as e:
        raise HTTPException(502, f"decision failed: {e}") from e
    if outcome is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="no paid openrouter key carries llm:decision",
        )
    return DecisionResponse(
        answers=outcome.answers, provider=outcome.provider, model=outcome.model,
        model_served=outcome.model_served, tokens_in=outcome.tokens_in,
        tokens_out=outcome.tokens_out, cost_usd=outcome.cost_usd,
        latency_ms=outcome.latency_ms, key_label=outcome.key_label,
        request_id=outcome.request_id,
    )


class TranscribeResponse(BaseModel):
    text: str
    provider: str
    model: str
    model_served: str | None = None
    cost_usd: float
    latency_ms: int
    key_label: str
    request_id: int = Field(description="usage_log.id for this call.")


# 25 MB — Whisper's hard limit at both Groq and OpenAI.
_MAX_AUDIO_BYTES = 25 * 1024 * 1024


_AUDIO_READ_CHUNK = 1024 * 1024


async def _read_audio_upload(file: UploadFile) -> bytes:
    """Shared validation for both transcription entry points.

    Reads in chunks and stops at the limit: `await file.read()` pulled the whole
    upload into memory BEFORE the size check, so an oversized body cost its full
    size in RAM per request (2026-10-03 review). The multipart part is already
    spooled by Starlette, so the declared `file.size` is checked first and a
    chunked read bounds memory for anything that under-reports it."""
    too_big = HTTPException(413, f"audio exceeds {_MAX_AUDIO_BYTES // (1024 * 1024)} MB")
    if file.size is not None and file.size > _MAX_AUDIO_BYTES:
        raise too_big
    chunks: list[bytes] = []
    total = 0
    while chunk := await file.read(_AUDIO_READ_CHUNK):
        total += len(chunk)
        if total > _MAX_AUDIO_BYTES:
            raise too_big
        chunks.append(chunk)
    if not total:
        raise HTTPException(400, "empty audio file")
    return b"".join(chunks)


@router.post("/transcribe", response_model=TranscribeResponse)
async def transcribe_endpoint(
    file: UploadFile = File(...),
    workflow: str | None = Query(None),
    key_tier: KeyTier = Query("auto", description="auto | paid | free (docs/api.md Key tier)"),
    ctx: ProjectCtx = Depends(require_project),
) -> TranscribeResponse:
    """Audio → text, SYNCHRONOUS. Multipart `file`. Chain: groq → local →
    gemini → openai. Prefer POST /v1/transcribe/jobs when the slow local
    fallback might serve — see that route."""
    _require_capability_scope(ctx, scope_for("transcription"))
    audio = await _read_audio_upload(file)
    await admit_request(ctx.project)

    try:
        outcome = await run_transcribe(
            project=ctx.project, audio=audio,
            filename=file.filename or "audio.ogg", workflow=workflow, key_tier=key_tier,
        )
    except TranscribeFailed as e:
        raise HTTPException(502, f"transcription failed: {e}") from e
    if outcome is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="no transcription key available",
        )
    return TranscribeResponse(
        text=outcome.text, provider=outcome.provider, model=outcome.model,
        model_served=outcome.model_served,
        cost_usd=outcome.cost_usd, latency_ms=outcome.latency_ms,
        key_label=outcome.key_label, request_id=outcome.request_id,
    )


# ─── speech — text → audio (Gemini TTS, paid keys only) ────────────────────

# Gemini TTS prebuilt voices (https://ai.google.dev/gemini-api/docs/speech-generation).
SPEECH_VOICES = frozenset({
    "Zephyr", "Puck", "Charon", "Kore", "Fenrir", "Leda", "Orus", "Aoede", "Callirrhoe",
    "Autonoe", "Enceladus", "Iapetus", "Umbriel", "Algieba", "Despina", "Erinome",
    "Algenib", "Rasalgethi", "Laomedeia", "Achernar", "Alnilam", "Schedar", "Gacrux",
    "Pulcherrima", "Achird", "Zubenelgenubi", "Vindemiatrix", "Sadachbia", "Sadaltager",
    "Sulafat",
})
SPEECH_MAX_CHARS = 5000


class SpeechRequest(BaseModel):
    text: str = Field(min_length=1, max_length=SPEECH_MAX_CHARS)
    voice: str = Field("Kore", description="Gemini prebuilt or replicated voice ID. "
                                            "Required ElevenLabs voice ID with an ElevenLabs model pin.")
    style: str | None = Field(None, max_length=300,
                              description="Delivery hint, e.g. 'warmly, calm pace'.")
    model: str | None = Field(None, description="override the lane model "
                                                "(gemini-3.8-flash-tts by default)")
    workflow: str | None = None
    # docs/api.md "Key tier": speech runs on paid keys only, so "free" is rejected.
    key_tier: KeyTier = "auto"

    @field_validator("key_tier")
    @classmethod
    def _paid_lane_tier(_cls, v: str) -> str:
        return paid_lane(v, "speech")

    @field_validator("text")
    @classmethod
    def _nonblank(_cls, v: str) -> str:
        if not v.strip():
            raise ValueError("text must not be blank")
        return v

    @model_validator(mode="after")
    def _known_voice(self) -> SpeechRequest:
        if is_elevenlabs_pin(self.model):
            if "voice" not in self.model_fields_set or not valid_elevenlabs_voice(self.voice):
                raise ValueError("An ElevenLabs model requires an explicit ElevenLabs voice ID")
            if self.style and self.style.strip():
                raise ValueError("Speech style instructions are supported on Gemini only")
        elif self.voice not in SPEECH_VOICES and not is_replicated_voice(self.voice):
            raise ValueError(f"unknown voice {self.voice!r}; a replicated voice id (voice_…) or one of: "
                             f"{', '.join(sorted(SPEECH_VOICES))}")
        return self


class SpeechResponse(BaseModel):
    audio_base64: str
    mime_type: str
    voice: str
    audio_s: float
    provider: str
    model: str
    model_served: str | None = None
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: int
    key_label: str
    request_id: int = Field(description="usage_log.id for this call.")


@router.post("/speech", response_model=SpeechResponse)
async def speech_endpoint(
    body: SpeechRequest,
    ctx: ProjectCtx = Depends(require_project),
) -> SpeechResponse:
    """Synchronous WAV speech on paid llm:speech keys. ElevenLabs requires an explicit model pin."""
    _require_capability_scope(ctx, scope_for("speech"))
    _validate_pin(body.model, "speech", speech_pin_providers())
    await admit_request(ctx.project)
    try:
        outcome = await run_speech(
            project=ctx.project, text=body.text, voice=body.voice, style=body.style,
            model=body.model, workflow=body.workflow,
        )
    except SpeechFailed as e:
        raise HTTPException(502, f"speech failed: {e}") from e
    if outcome is None:
        provider = "elevenlabs" if is_elevenlabs_pin(body.model) else "gemini"
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"no paid {provider} key carries llm:speech",
        )
    return SpeechResponse(
        audio_base64=base64.b64encode(outcome.audio).decode(), mime_type=outcome.mime_type,
        voice=outcome.voice, audio_s=outcome.audio_s, provider=outcome.provider,
        model=outcome.model, model_served=outcome.model_served,
        tokens_in=outcome.tokens_in, tokens_out=outcome.tokens_out,
        cost_usd=outcome.cost_usd, latency_ms=outcome.latency_ms,
        key_label=outcome.key_label, request_id=outcome.request_id,
    )


# ─── chat:deep — async job API (see services/deep_jobs.py for why) ─────────


class DeepRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1)
    model: str | None = Field(None, description="override provider's default model")
    # Same cost-guard-reservation rationale as ChatRequest (2026-07-16); the
    # deep lane legitimately generates long answers, so its ceiling is higher.
    max_tokens: int = Field(4096, ge=1, le=32768)
    temperature: float = Field(0.7, ge=0.0, le=2.0)
    workflow: str | None = None


class DeepSubmitResponse(BaseModel):
    job_id: int
    status: str = "pending"
    poll_url: str
    poll_after_s: int = Field(description="suggested wait before the first poll")


class ModelObservation(BaseModel):
    model: str
    kind: str = Field(description="response|thread_config|session_init")
    source: str


class JobEvidence(BaseModel):
    """Subscription jobs only: what served the job and how well that is evidenced."""
    provider: str | None = None
    account_id: str | None = None
    billing_mode: str | None = Field(None, description="from the run's billing type")
    model_requested: str | None = Field(None, description="the requested pin")
    model_served: str | None = Field(
        None, description="the best observed model, labelled by model_served_kind (it may be "
                          "only a thread_config or session_init value); null when none was "
                          "observed - never the requested model. The top-level poll "
                          "`model_served` is stricter: response-level evidence only")
    model_served_kind: str = Field(
        "unknown", description="response (API response message) | thread_config (the CLI's "
        "thread configuration, not proof of each response's backend) | session_init | unknown")
    model_served_source: str = "none"
    model_observations: list[ModelObservation] = Field(default_factory=list)
    run_status: str | None = Field(
        None, description="pending|running while in flight; completed|failed|cancelled|timed_out "
                          "once terminal")
    observations_truncated: bool = Field(
        False, description="an observation was dropped or evicted at the cap of 10")
    observations_complete: bool = Field(
        True, description="false when observations_truncated: the summary may be incomplete")
    failover: dict[str, Any] | None = Field(
        None, description="set when the queued run moved to the other subscription provider "
                          "because its own account was out of quota (docs/agent-runs.md "
                          "\"Quota failover\"): from/to provider, account and model, reason, "
                          "paused_until, at, hops")
    model_rerouted: bool | None = Field(
        None, description="false ONLY for a completed Codex app-server run (reroute notifications "
                          "are observed there and fail the run closed); null when unknown "
                          "(Claude, Codex exec, nothing observed, or a run that did not complete)")


class DeepJobResponse(BaseModel):
    job_id: int
    status: str = Field(description="pending|done|error|cancelled")
    trace_id: str | None = Field(None, description="client trace id given at submit, if any")
    labels: dict[str, str] | None = Field(None, description="client labels given at submit, if any")
    priority: Literal["interactive", "batch"] | None = Field(
        None, description="claim priority of the job: interactive jobs are claimed before batch")
    cancel_requested: bool | None = Field(
        None, description="true while a cancel was requested but the job is not terminal yet")
    text: str | None = None
    provider: str | None = None
    model: str | None = None
    requested_model: str | None = Field(None, description="requested model pin, if provided")
    model_served: str | None = Field(
        None,
        description="independently reported served model, when available. For subscription "
                    "runs only response-level evidence fills it (an API response message); "
                    "thread_config / session_init / nothing leave it null (see `evidence`); "
                    "never inferred from the requested pin",
    )
    tokens_in: int | None = None
    tokens_out: int | None = None
    total_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cache_in_input: bool | None = Field(
        None, description="subscription jobs: do `tokens_in` already hold the cache counts (Codex) or are "
                          "they apart (Claude); null when not known or when attempts of both kinds are summed")
    reasoning_tokens: int | None = None
    cost_usd: float | None = None
    billing_type: str | None = None
    key_tier: Literal["free", "trial", "paid"] | None = Field(
        None, description="Tier of the key that answered, if recorded. No inference from the request or price.")
    account_id: str | None = Field(
        None, description="subscription jobs: which login (account) served the run")
    latency_ms: int | None = None
    key_label: str | None = None
    request_id: int | None = None
    evidence: JobEvidence | None = Field(
        None, description="subscription jobs only: served-model evidence (see docs/api.md)")
    error: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    finish_reason: str | None = None
    refusal: str | None = None
    route: dict[str, Any] | None = Field(
        None, description="route queue name, version and execution result. Named video jobs "
                          "report the route pinned at admission, with the chosen step after completion")
    files: list[dict[str, Any]] | None = None
    video_base64: str | None = Field(
        None, description="video jobs only: the finished clip (base64); `text` stays null")
    image_base64: str | None = Field(
        None, description="image jobs (POST /v1/images/jobs) only: the finished image "
                          "(base64, type in `mime_type`); `text` stays null")
    video_url: str | None = None
    billing_status: str | None = None
    mime_type: str | None = Field(
        None, description="video / image jobs only, e.g. video/mp4, image/jpeg")
    video_s: float | None = Field(None, description="video jobs only: clip length, seconds")
    # Always null since 2026-12-23: only the removed self-hosted vision model
    # filled them. Kept so a client that reads the keys does not break.
    vision_type: str | None = Field(None, description="deprecated, always null")
    vision_format: str | None = Field(None, description="deprecated, always null")
    poll_after_s: int | None = Field(
        None, description="present only while status=pending"
    )
    error_code: str | None = Field(
        None, description="stable machine-readable reason for status=error|cancelled "
                          "(docs/api.md, agent.job_status.error_code); `error` stays free text")
    queued_ms: int | None = Field(
        None, description="submit -> first execution start (still growing while queued)")
    run_ms: int | None = Field(
        None, description="first execution start -> end (or now while running); includes any "
                          "quota wait or tool wait after the start")
    pending_reason: str | None = Field(
        None, description="status=pending only: queued | running | tool_wait | waiting_quota | "
                          "capacity_busy")
    retry_at: datetime | None = Field(
        None, description="waiting_quota / capacity_busy: when the job becomes runnable again; "
                          "error_code=quota_exhausted of a queue job: the earliest quota reset, "
                          "null when unknown (UTC, with offset)")


def _require_image_access(ctx: ProjectCtx, messages: list[dict[str, Any]], *,
                          check_decode: bool = True, capability: str | None = None) -> None:
    """image_url / video_url / file blocks are gated by content, not capability name:
    any job carrying one reaches a vision-capable model, so it needs llm:vision (403,
    checked first). Inline video / PDF also need capability=vision and must pass
    inline_media_problem (400); unless `check_decode` is off, an inline image must be
    one some provider can decode (400)."""
    media = media_kinds(messages)
    image = has_image(messages)
    if not image and not media:
        return
    _require_capability_scope(ctx, scope_for("vision"))
    if media:
        if capability != "vision":
            raise HTTPException(400, "inline video / PDF (video_url or file blocks) "
                                     "require capability=vision")
        if problem := inline_media_problem(messages):
            raise HTTPException(400, problem)
    if image and check_decode and (problem := inline_image_problem(messages)):
        # A file no provider can decode must fail HERE, permanently — not walk
        # the chain, retry eight times and be resubmitted by the client (see
        # services/vision_payload.py for the 8-passes-in-24h case behind this).
        raise HTTPException(400, problem)


@router.post("/deep", response_model=DeepSubmitResponse, status_code=status.HTTP_202_ACCEPTED)
async def deep_submit(
    body: DeepRequest,
    response: Response,
    ctx: ProjectCtx = Depends(require_project),
) -> DeepSubmitResponse:
    """Submit a chat:deep (long-context/reasoning, 1M-token nemotron) request.
    Returns immediately with a job_id — poll GET /v1/deep/{job_id} for the
    result. Real latency has been observed up to ~8 minutes."""
    _require_capability_scope(ctx, scope_for("chat:deep"))
    messages = [m.model_dump() for m in body.messages]
    _require_image_access(ctx, messages, capability="chat:deep")
    _validate_pin(body.model, "chat:deep")
    # submit_deep_job needs a real autoincrementing BIGSERIAL id — SQLite
    # doesn't do that for BigInteger, so this whole path is exercised only by
    # the Postgres-only test_deep_submit_creates_job_and_runs_in_background.
    job_id = await submit_deep_job(  # pragma: no cover
        project=ctx.project,
        messages=messages,
        model=body.model, max_tokens=body.max_tokens, temperature=body.temperature,
        workflow=body.workflow, charge_request=True,
    )
    response.headers[REQUEST_ID_HEADER] = job_request_id(job_id)  # pragma: no cover
    return DeepSubmitResponse(  # pragma: no cover
        job_id=job_id, poll_url=f"/v1/deep/{job_id}", poll_after_s=5,
    )


def _job_evidence(meta: dict[str, Any], request: dict[str, Any] | None = None,
                  run_status: str | None = None) -> JobEvidence | None:
    """Evidence envelope of a subscription (client_job) run, for any status; None for a plain job.
    Derived from the stored observations, so it is also available while the run is in flight."""
    cj = (request or {}).get("client_job")
    if not cj and not (meta.get("account_id") and meta.get("provider")
                       and "model_served_kind" in meta):
        return None
    cj = cj or {}
    truncated = bool(meta.get("observations_truncated"))
    served = served_model_meta(meta.get("model_observations"), truncated)
    outcome = meta.get("run_outcome")
    return JobEvidence(
        provider=meta.get("provider") or cj.get("provider"),
        account_id=meta.get("account_id") or (request or {}).get("account_id"),
        billing_mode=meta.get("billing_type"),
        model_requested=meta.get("model") or cj.get("model"),
        model_served=served["model_observed_best"],
        model_served_kind=served["model_served_kind"],
        model_served_source=served["model_served_source"],
        model_observations=[ModelObservation(**o) for o in served["model_observations"]],
        run_status=outcome or run_status,
        observations_truncated=truncated, observations_complete=not truncated,
        model_rerouted=False if outcome == "completed" and meta.get("app_server_path") else None,
        failover=(request or {}).get("failover"),
    )


_SYNC_FILES: Any = object()  # `files` not resolved by the caller: inline content only


async def _row_files(row: Any) -> list[dict[str, Any]] | None:
    """The job's files with bytes read from deep_job_files where they live there."""
    if row.status != "done":
        return None
    return await resolve_live_files(row.id, (row.result_meta or {}).get("files"))


def _job_response(row: Any, files: Any = _SYNC_FILES) -> DeepJobResponse:
    """Shape a deep_jobs row into the poll response — shared by /v1/deep and
    /v1/jobs.

    `done` is the ONLY terminal-success status. Everything not-yet-terminal —
    `pending` AND `running` (the dispatcher claims a job as `running` while it
    executes, a state the old fire-and-forget path never had) — must map to a
    `pending` response so the client keeps polling; falling through to `done`
    would hand back status=done with text=null and the client would stop
    polling on an empty answer. Any unexpected status defaults to pending for
    the same fail-safe reason."""
    request = getattr(row, "request", None) or {}
    meta = row.result_meta or {}
    # A quota failover changes the route, never what the client asked for.
    requested_model = ((request.get("failover") or {}).get("original_model")
                       or (request.get("client_job") or {}).get("model") or request.get("model"))
    # Subscription runs only: the account is chosen at creation and never changes.
    account_id = request.get("account_id") if request.get("client_job") else None
    named_video_route = video_route_meta(request.get(VIDEO_ROUTE_FIELD))
    route = meta.get("route") or named_video_route
    if route:
        # Candidate configuration is exposed by the scoped observability API.
        route = {key: value for key, value in route.items() if key not in ("plan", "skipped_steps")}
    now = datetime.now(UTC).replace(tzinfo=None)
    queued_ms, run_ms = job_timing(getattr(row, "created_at", None), meta.get("first_started_at"),
                                   getattr(row, "started_at", None),
                                   getattr(row, "completed_at", None), now)
    tags: dict[str, Any] = {"trace_id": getattr(row, "trace_id", None),
                            "labels": getattr(row, "labels", None),
                            "queued_ms": queued_ms, "run_ms": run_ms,
                            "error_code": error_code(str(row.status), meta.get("error_class"),
                                                     getattr(row, "error_message", None)),
                            "priority": priority_name(getattr(row, "priority", None))}
    if row.status == "error":
        return DeepJobResponse(job_id=row.id, status="error", error=row.error_message,
                               requested_model=requested_model, account_id=account_id,
                               retry_at=meta.get("quota_resets_at"),
                               evidence=_job_evidence(row.result_meta or {}, request, "failed"),
                               route=route, **tags)
    if row.status == "cancelled":
        return DeepJobResponse(job_id=row.id, status="cancelled",
                               requested_model=requested_model, account_id=account_id,
                               evidence=_job_evidence(row.result_meta or {}, request, "cancelled"),
                               route=named_video_route, **tags)
    if row.status != "done":
        pending_tool = (row.result_meta or {}).get("client_tool") or {}
        call = None
        if is_waiting(pending_tool):
            call = {"id": pending_tool["call_id"], "type": "function",
                    "function": {"name": pending_tool["name"],
                                 "arguments": pending_tool["arguments"]}}
        reason, retry_at = pending_detail(str(row.status), getattr(row, "run_after", None),
                                          meta.get("pending_reason"), call is not None, now)
        return DeepJobResponse(
            job_id=row.id, status="pending", pending_reason=reason, retry_at=retry_at,
            requested_model=requested_model, account_id=account_id, route=named_video_route,
            evidence=_job_evidence(row.result_meta or {}, request, str(row.status)),
            cancel_requested=True if getattr(row, "cancel_requested", False) else None, **tags,
            poll_after_s=next_poll_after_s(row.created_at) if call is None else None,
            tool_calls=[call] if call else None,
            finish_reason="tool_calls" if call else None,
        )
    is_video = getattr(row, "capability", None) == "video"
    is_image = getattr(row, "capability", None) == "image"
    return DeepJobResponse(
        job_id=row.id, status="done", text=None if is_video or is_image else row.result_text,
        video_base64=row.result_text if is_video else None,
        image_base64=row.result_text if is_image else None,
        video_url=meta.get("video_url"), billing_status=meta.get("billing_status"),
        mime_type=meta.get("mime_type"), video_s=meta.get("video_s"),
        provider=meta.get("provider"), model=meta.get("model"),
        requested_model=requested_model,
        model_served=meta.get("model_served"),
        evidence=_job_evidence(meta, request, "completed"),
        tokens_in=meta.get("tokens_in"), tokens_out=meta.get("tokens_out"),
        total_tokens=meta.get("total_tokens"),
        cache_read_tokens=meta.get("cache_read_tokens"),
        account_id=meta.get("account_id") or account_id,
        cache_write_tokens=meta.get("cache_write_tokens"),
        cache_in_input=meta.get("cache_in_input"),
        reasoning_tokens=meta.get("reasoning_tokens"),
        cost_usd=meta.get("cost_usd"), latency_ms=meta.get("latency_ms"),
        billing_type=meta.get("billing_type"),
        key_tier=(None if meta.get("provider") in SUBSCRIPTION_PROVIDERS
                  or meta.get("billing_type") == "subscription" else _served_tier(meta.get("key_tier"))),
        key_label=meta.get("key_label"), request_id=meta.get("request_id"),
        tool_calls=meta.get("tool_calls"), finish_reason=meta.get("finish_reason"),
        refusal=meta.get("refusal"), route=route,
        files=live_files(meta.get("files")) if files is _SYNC_FILES else files,
        **tags,
    )


def _stepan_response(row: Any) -> DeepJobResponse:
    # Never expose run metadata, diagnostics, tool history or files to the public caller.
    if row.status != "done":
        state = row.status if row.status in ("cancelled", "error") else "pending"
        return DeepJobResponse(job_id=row.id, status=state)
    meta = row.result_meta or {}
    if (meta.get("provider") != "codex-sub" or meta.get("model") != stepan_public.PIN
            or meta.get("billing_type") != "subscription" or meta.get("cost_usd") not in (None, 0)
            or meta.get("key_tier") or meta.get("files") or meta.get("tool_calls")
            or meta.get("client_tool_history") or not (row.result_text or "").strip()):
        return DeepJobResponse(job_id=row.id, status="error")
    return DeepJobResponse(job_id=row.id, status="done", text=row.result_text, provider="codex-sub",
                           model=stepan_public.PIN, billing_type="subscription")


def _require_agent_read_access(ctx: ProjectCtx, row: Any) -> None:
    """Re-authorize reading an agent/subscription job. The gate runs at read time,
    not only at submit, so revoking llm:agent or dropping the project from
    AGENT_ALLOWED_PROJECT_IDS also closes already-created results on EVERY poll route."""
    # Speech audio and receipt status are only served by the scoped no-store routes.
    if row.capability == "speech":
        raise HTTPException(404, "job not found")
    request = row.request or {}
    client = request.get("client_job") or {}
    if isinstance(ctx, StepanTextCtx) and not stepan_public.matches_job(row.capability, request):
        raise HTTPException(404, "job not found")
    if request.get("queue") == NIGHTLY_QUEUE or (client.get("route") or {}).get("queue") == NIGHTLY_QUEUE:
        if (ctx.project.id != NIGHTLY.owner_project_id or not ctx.has_scope(AGENT_SCOPE)
                or not ctx.has_scope("llm:chat") or not project_allowed(ctx.project.id)):
            raise HTTPException(403, "nightly route not available")
        if row.capability.startswith("agent:"):
            violation = policy_violation(ctx.project.id, request.get("model"), request.get("account_id", ""),
                                         row.capability, queue=NIGHTLY_QUEUE)
            if violation:
                raise AgentPolicyViolation(violation)
        return
    if request.get("queue") == VIDEO_QUEUE or client.get("confirm_video_model") is True:
        if (not ctx.has_scope(AGENT_SCOPE) or not ctx.has_scope("llm:vision")
                or subscription_chain.video_problem(ctx.project)):
            raise HTTPException(403, "video.recognize is not available to this project")
        if client.get("confirm_video_model") is True:
            problem = policy_violation(ctx.project.id, request.get("model"),
                                       request.get("account_id", ""), row.capability, queue=VIDEO_QUEUE)
            if problem:
                raise AgentPolicyViolation(problem)
        return
    if not row.capability.startswith("agent:"):
        return
    if not isinstance(ctx, StepanTextCtx) and not ctx.has_scope(AGENT_SCOPE):
        raise HTTPException(403, f"project lacks scope: {AGENT_SCOPE}")
    if not project_allowed(ctx.project.id):
        raise AgentProjectNotAllowed(ctx.project.id)
    violation = policy_violation(ctx.project.id, request.get("model"), request.get("account_id", ""),
                                 row.capability)
    if violation:
        raise AgentPolicyViolation(violation)


@router.get("/deep/{job_id}", response_model=DeepJobResponse)
async def deep_poll(
    job_id: int,
    response: Response,
    ctx: ProjectCtx = Depends(require_project),
) -> DeepJobResponse:
    row = await get_job(job_id, ctx.project.id, generic=True)
    if row is None:
        raise HTTPException(404, "job not found")
    _require_agent_read_access(ctx, row)
    response.headers[REQUEST_ID_HEADER] = job_request_id(job_id)  # pragma: no cover
    return _job_response(row, await _row_files(row))  # pragma: no cover


# ─── Generic async jobs — submit+poll for ANY chat capability (Phase 4) ─────
#
# Same submit/poll shape as /v1/deep, opened to every chat capability: the
# caller gets a guaranteed answer (exhaustive rotation, no held connection that
# a slow provider could 504). Sync /v1/chat no longer exists (410 above). See
# docs/routing.md and services/deep_jobs.py.


class JobSubmitResponse(BaseModel):
    job_id: int
    status: str = "pending"
    poll_url: str
    poll_after_s: int = Field(description="suggested wait before the first poll")
    trace_id: str | None = None
    labels: dict[str, str] | None = None


class ChatJobSubmitResponse(JobSubmitResponse):
    wait_s: int | None = Field(default=None, description=(
        "agent queues: one pass of the chain ends within this many seconds, every step at its "
        "full timeout; a client that waits less may leave before the last model answers"))


def _client_request(body: ChatRequest, queue: str | None = None) -> dict[str, Any]:
    """The client payload as the plain path stores it (== the plain payload_hash input). Subscription
    jobs hash THIS too, with or without an Idempotency-Key: the broker-picked account must neither
    cause a 409 nor let one request run twice past the in-flight dedup."""
    return build_request(
        messages=[m.model_dump(exclude_unset=True) for m in body.messages], model=body.model,
        max_tokens=body.max_tokens, temperature=body.temperature,
        response_format=body.response_format, workflow=body.workflow,
        extra=({"tools": [t.model_dump(exclude_none=True) for t in body.tools],
                "tool_choice": body.tool_choice,
                # only when set, so payload hashes of older clients do not change
                **({"terminal_tools": body.terminal_tools} if body.terminal_tools else {})}
               if body.tools else {}) | ({"no_shell": True} if body.no_shell else {})
        | ({"strict_provider": True} if body.strict_provider else {})
        # only when not "auto", so payload hashes of existing clients do not change
        | ({"key_tier": body.key_tier} if body.key_tier != "auto" else {})
        | ({"no_paid": True} if body.no_paid else {})
        | ({"subscription_models": body.subscription_models} if body.subscription_models else {})
        # only for `?queue=` jobs, so payload hashes of capability jobs do not change
        | ({"queue": queue} if queue else {}))


async def _replay(ctx: ProjectCtx, job_id: int) -> JSONResponse:
    """200 + the job's CURRENT poll body for an Idempotency-Key replay (never a new job)."""
    row = await get_job(job_id, ctx.project.id, generic=True)
    if row is None:  # pragma: no cover — pruned between the key lookup and this read
        raise HTTPException(404, "job not found")
    _require_agent_read_access(ctx, row)
    content = {**jsonable_encoder(_job_response(row, await _row_files(row))), "poll_url": f"/v1/jobs/{job_id}"}
    return JSONResponse(content, headers={
        "Idempotent-Replay": "true", REQUEST_ID_HEADER: job_request_id(job_id)})


_SPEECH_PRIVATE = {"Cache-Control": "private, no-store"}
_SPEECH_KEY_MAX_AGE_MS = 24 * 60 * 60 * 1000


class _SpeechJobStatus(BaseModel):
    job_id: int
    status: Literal["pending", "running", "done", "error", "unknown", "cancelled"]
    status_url: str
    result_url: str | None = None
    poll_after_s: int | None = None
    error_code: str | None = None


def _speech_key(key: str, *, check_age: bool = True) -> str:
    try:
        check_token(key, "Idempotency-Key")
        prefix, stamp, identity = key.split("-", 2)
        parsed = UUID(identity)
        if (prefix != "tts" or len(stamp) != 13 or not stamp.isascii() or not stamp.isdecimal()
                or parsed.version != 4 or str(parsed) != identity):
            raise ValueError
    except ValueError as exc:
        raise HTTPException(422, "invalid speech idempotency key", headers=_SPEECH_PRIVATE) from exc
    if not check_age:
        return key
    now = int(datetime.now(UTC).timestamp() * 1000)
    created = int(stamp)
    if created > now + 120_000 or created < now - _SPEECH_KEY_MAX_AGE_MS:
        raise HTTPException(422, "expired or future speech idempotency key", headers=_SPEECH_PRIVATE)
    return key


async def _speech_status(project_id: int, job_id: int) -> _SpeechJobStatus:
    row = await speech_jobs._read_speech_job(project_id, job_id)
    if row is None:
        raise HTTPException(404, "speech job not found", headers=_SPEECH_PRIVATE)
    state = "unknown" if row.error_message == "speech_outcome_unknown" else row.status
    path = f"/v1/speech/jobs/{job_id}"
    return _SpeechJobStatus(
        job_id=job_id, status=state, status_url=path,
        result_url=f"{path}/result" if state == "done" else None,
        poll_after_s=2 if state in ("pending", "running") else None,
        error_code=row.error_message if state in ("error", "unknown") else None,
    )


@router.post("/speech/jobs", response_model=_SpeechJobStatus, status_code=202,
             responses={200: {"model": _SpeechJobStatus, "description": "Idempotent replay"}})
async def speech_job_submit(
    body: SpeechRequest,
    response: Response,
    idempotency_key: Annotated[str, Header(description="tts-<unix-ms>-<uuid-v4>")],
    ctx: ProjectCtx = Depends(require_project),
) -> _SpeechJobStatus:
    _require_capability_scope(ctx, scope_for("speech"))
    if not get_settings().ASYNC_SPEECH_ADMISSION_ENABLED:
        raise HTTPException(503, "speech admission disabled", headers=_SPEECH_PRIVATE)
    key = _speech_key(idempotency_key)
    _validate_pin(body.model, "speech")
    if speech_jobs._queued_speech_model(body.model) is None:
        raise HTTPException(400 if body.model else 503, "unsupported queued speech model",
                            headers=_SPEECH_PRIVATE)
    try:
        accepted = await submit_job_ex(
            project=ctx.project, capability="speech",
            messages=[], model=body.model, max_tokens=0, temperature=0.0,
            response_format=None, workflow=body.workflow, idempotency_key=key,
            keyed_admission=True,
            extra={"speech_text": body.text, "speech_voice": body.voice, "speech_style": body.style},
        )
    except IdempotencyConflict as exc:
        raise HTTPException(409, "idempotency_key_conflict", headers=_SPEECH_PRIVATE) from exc
    response.headers.update(_SPEECH_PRIVATE)
    response.headers[REQUEST_ID_HEADER] = job_request_id(accepted.job_id)
    if accepted.replayed:
        response.status_code = 200
        response.headers["Idempotent-Replay"] = "true"
        return await _speech_status(ctx.project.id, accepted.job_id)
    return _SpeechJobStatus(job_id=accepted.job_id, status="pending",
                            status_url=f"/v1/speech/jobs/{accepted.job_id}", poll_after_s=2)


@router.get("/speech/jobs/by-key/{key}", response_model=_SpeechJobStatus)
async def speech_job_by_key(
    key: str, response: Response, ctx: ProjectCtx = Depends(require_project),
) -> _SpeechJobStatus:
    _require_capability_scope(ctx, scope_for("speech"))
    job_id = await speech_jobs._read_speech_id_by_key(ctx.project.id, _speech_key(key, check_age=False))
    if job_id is None:
        raise HTTPException(404, "speech job not found", headers=_SPEECH_PRIVATE)
    response.headers.update(_SPEECH_PRIVATE)
    response.headers[REQUEST_ID_HEADER] = job_request_id(job_id)
    return await _speech_status(ctx.project.id, job_id)


@router.get("/speech/jobs/{job_id}", response_model=_SpeechJobStatus)
async def speech_job_status(
    job_id: int, response: Response, ctx: ProjectCtx = Depends(require_project),
) -> _SpeechJobStatus:
    _require_capability_scope(ctx, scope_for("speech"))
    response.headers.update(_SPEECH_PRIVATE)
    response.headers[REQUEST_ID_HEADER] = job_request_id(job_id)
    return await _speech_status(ctx.project.id, job_id)


@router.get("/speech/jobs/{job_id}/result", response_class=Response)
async def speech_job_result(job_id: int, ctx: ProjectCtx = Depends(require_project)) -> Response:
    _require_capability_scope(ctx, scope_for("speech"))
    job = await _speech_status(ctx.project.id, job_id)
    if job.status != "done":
        raise HTTPException(409, "speech result not available", headers=_SPEECH_PRIVATE)
    hit = await speech_jobs._read_speech_audio(ctx.project.id, job_id)
    if hit is None:
        raise HTTPException(410, "speech result expired", headers=_SPEECH_PRIVATE)
    audio, mime = hit
    return Response(content=audio, media_type=mime, headers={
        **_SPEECH_PRIVATE, "X-Content-Type-Options": "nosniff",
        REQUEST_ID_HEADER: job_request_id(job_id),
    })


async def _queue_capability(name: str, capability: str | None, model: str | None) -> str:
    """The lane of route queue `name` for a `?queue=` submit; HTTP errors for a switched-off
    feature, an unknown queue, a conflicting `capability` or a model pin."""
    if not get_settings().ROUTE_QUEUES_ENABLED:
        raise QueueRefused(503, "route queues are switched off", QUEUES_OFF)
    version = await route_queues.resolve(name)
    if version is None:
        raise QueueRefused(404, f"unknown route queue {name!r}", QUEUE_ABSENT)
    if name == NIGHTLY_QUEUE and version != NIGHTLY:
        raise HTTPException(503, "nightly route changed")
    if (capability is not None and capability != version.capability
            and (not version.is_agent or name == NIGHTLY_QUEUE or capability not in _JOB_CAPABILITIES)):
        # an agent chain decides itself, see `_on_agent_chain`
        raise _other_lane(name, version.capability, capability)
    if version.capability == "video":
        raise HTTPException(400, "Use POST /v1/video/jobs?queue=... for a video queue")
    if model:
        raise HTTPException(400, "model and queue are exclusive: the queue chooses the models")
    return version.capability


def _other_lane(name: str, serves: str, asked: str) -> HTTPException:
    return HTTPException(400, f"queue {name!r} serves {serves}, not capability={asked}")


def _never_bills(step: QueueStep) -> bool:
    return step.provider in SUBSCRIPTION_PROVIDERS or (
        step.tier != "paid" and step.provider not in paid_providers()
        and not bills_on_free_key(step.model))


def _on_agent_chain(chain: QueueVersion, asked: str | None,
                    body: ChatRequest) -> tuple[str, ChatRequest]:
    """The lane and the body of a request to agent chain `chain`. A caller need not know the
    chain's lane. An image, an inline video / PDF or `capability=vision` runs only on the steps with
    vision; no such step = 400. Any request that leaves the chain's own lane, or names another
    `capability`, runs as `no_paid`: its steps, retries and keys differ from the usual walk, so a
    paid call there would be new spending. Nothing but paid steps for it = 400."""
    messages = [m.model_dump(exclude_unset=True) for m in body.messages]
    media = media_kinds(messages)
    sees = bool(media) or asked == "vision" or has_image(messages)
    served = on_lane(chain, "vision", inline_media=bool(media)) if sees else chain
    if not served.steps:
        if media:
            return chain.capability, body      # _require_image_access names the reason
        raise HTTPException(400, f"queue {chain.name!r} has no model with vision")
    if served is chain and asked in (None, chain.capability):
        return chain.capability, body
    if body.key_tier == "paid" or not any(_never_bills(s) for s in served.steps):
        if asked not in (None, chain.capability):
            raise _other_lane(chain.name, chain.capability, asked)
        if media:
            return chain.capability, body      # _require_image_access refuses it on this lane
        raise HTTPException(400, f"queue {chain.name!r} has only paid models with vision")
    return served.capability, body.model_copy(update={"no_paid": True})


async def _admit_subscription_only(ctx: ProjectCtx, capability: str, queue: str | None,
                                   request: dict[str, Any]) -> None:
    """Refuse a subscription-only submit that no subscription could serve, before a job exists.
    The dispatcher decides again from the queue active then (job_queue._run_subscription_only)."""
    if not ctx.has_scope(AGENT_SCOPE):
        raise HTTPException(403, f"project lacks scope: {AGENT_SCOPE}")
    if not project_allowed(ctx.project.id):
        raise AgentProjectNotAllowed(ctx.project.id)
    try:
        version = (await route_queues.resolve(queue, fresh=True) if queue
                   else await route_queues.for_capability(capability))
    except route_queues.QueueUnavailable as e:
        raise HTTPException(503, "Could not read route queue") from e
    if queue and version is None:
        raise QueueRefused(404, f"unknown route queue {queue!r}", QUEUE_ABSENT)
    routes = await subscription_only.routes(ctx.project, capability, request, version)
    if problem := subscription_only.request_problem(request, routes.models):
        raise HTTPException(400, f"key_tier 'subscription': {problem}")
    if problem := subscription_only.route_problem(ctx.project, routes):
        raise QueueRefused(409, f"key_tier 'subscription': {problem}", subscription_only.UNAVAILABLE)


class QueueReadiness(BaseModel):
    ready: bool = False
    reason: str
    queue: str
    version: int | None = None
    no_paid: bool = False
    key_tier: str | None = None


@router.get("/queues/{name}/readiness")
async def queue_readiness(
    name: Annotated[str, Path(pattern=NAME_RE.pattern)],
    require_subscription: bool = False,
    ctx: ProjectCtx = Depends(require_project),
    no_paid: bool = False,
    key_tier: Annotated[Literal["subscription"] | None, Query()] = None,
    subscription_models: Annotated[list[str] | None, Query(max_length=16)] = None,
) -> QueueReadiness:
    """Read the current queue and project policy without starting jobs or provider calls.
    `no_paid=true` is echoed: the proof that this Broker enforces the field of the same name
    on POST /v1/jobs (an older one ignores both). `key_tier=subscription` is echoed likewise and
    checks only the subscription steps such a job may use."""
    if subscription_models is not None:
        try:
            if key_tier is None:
                raise ValueError("subscription_models needs key_tier 'subscription'")
            subscription_only.check_models(subscription_models)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    only = {"key_tier": key_tier, "subscription_models": subscription_models} if key_tier else None
    result = await _queue_readiness(name, require_subscription or only is not None, ctx, only)
    result.no_paid = no_paid
    result.key_tier = key_tier
    return result


async def _queue_readiness(name: str, require_subscription: bool, ctx: ProjectCtx,
                           only: dict[str, Any] | None = None) -> QueueReadiness:
    if not get_settings().ROUTE_QUEUES_ENABLED:
        return QueueReadiness(queue=name, reason="queues_off")
    try:
        queue = await route_queues.resolve(name, fresh=True)
    except route_queues.QueueUnavailable as e:
        raise HTTPException(503, "Could not read route queue") from e
    if queue is None or ((queue.capability == "video" or name == VIDEO_QUEUE)
                         and queue.owner_project_id not in (None, ctx.project.id)):
        return QueueReadiness(queue=name, reason="queue_inactive")
    _require_capability_scope(ctx, scope_for(queue.capability))  # type: ignore[arg-type]
    if (queue.capability == "video" and all(s.provider == "vivix" for s in queue.steps)
            and vivix_runtime.get_runtime() is None):
        return QueueReadiness(queue=name, version=queue.version, reason="vivix_disabled")
    if only and name in (NIGHTLY_QUEUE, VIDEO_QUEUE):    # fixed routes: a submit is a 400
        return QueueReadiness(queue=name, version=queue.version, reason="key_tier_not_supported")
    if name == NIGHTLY_QUEUE:
        ready = (queue == NIGHTLY and ctx.has_scope(AGENT_SCOPE)
                 and any(subscription_chain.nightly_allowed(ctx.project, model) for model in NIGHTLY_MODELS))
        return QueueReadiness(queue=name, version=queue.version, ready=ready,
                              reason="ready" if ready else "subscription_not_configured")
    if name == VIDEO_QUEUE:
        problem = (subscription_chain.video_problem(ctx.project) if ctx.has_scope(AGENT_SCOPE)
                   else "subscription_project_not_allowed")
        return QueueReadiness(queue=name, version=queue.version, reason=problem or "ready",
                              ready=not problem)
    # The readiness gate and the worker must resolve opt-in family pins the same way.
    if only:
        models, _, proofs = await subscription_only.routes(ctx.project, queue.capability, only, queue)
    else:
        steps = [step for step in queue.steps if step.provider in SUBSCRIPTION_PROVIDERS]
        proofs = await subscription_chain.queue_model_proofs(ctx.project, steps)
        models, _ = subscription_chain.queue_subscription_routes(ctx.project, steps, frozenset(), proofs)
    result = QueueReadiness(queue=name, version=queue.version, reason="ready")
    if require_subscription and not models:
        result.reason = "subscription_required"
    elif models and (not ctx.has_scope(AGENT_SCOPE) or not project_allowed(ctx.project.id)):
        result.reason = "subscription_project_not_allowed"
    elif models and not any(subscription_chain.route_configured(ctx.project, model, proofs.get(model, frozenset()))
                            for model in models):
        result.reason = "subscription_not_configured"
    else:
        result.ready = True
    return result


@router.post("/jobs", response_model=ChatJobSubmitResponse, status_code=status.HTTP_202_ACCEPTED,
             responses={200: {"model": DeepJobResponse,
                              "description": "Idempotent-Replay: same Idempotency-Key + payload"},
                        409: {"description": "idempotency_key_conflict: key used with another payload"}})
async def jobs_submit(
    body: ChatRequest,
    response: Response,
    capability: str | None = Query(None, description="chat lane; default chat:fast"),
    queue: str | None = Query(None, description="route queue name (replaces `capability`)"),
    idempotency_key: Annotated[str | None, Header(
        description="<=128 chars [A-Za-z0-9._:-]; same key + payload returns the same job")] = None,
    x_trace_id: Annotated[str | None, Header(description="alternative to body `trace_id`")] = None,
    ctx: ProjectCtx = Depends(require_project),
) -> ChatJobSubmitResponse | JSONResponse:
    """Submit any chat `capability` as an async job. Returns a job_id
    immediately — poll GET /v1/jobs/{job_id}. Takes the same body shape as the
    removed sync chat (incl. response_format), but never holds the connection.
    `queue=<name>` runs the job on a route queue (routing/queues.py) instead: the queue fixes
    the lane and the models, so `model` is refused and `capability`, if given, must match (an
    agent chain decides itself, see `_on_agent_chain`)."""
    # A direct call (tests, internal callers) gets the Query() defaults themselves, not None.
    queue = queue if isinstance(queue, str) else None
    capability = capability if isinstance(capability, str) else None
    wait_s = None
    quick_no_route = False
    if queue is not None:
        asked, capability = capability, await _queue_capability(queue, capability, body.model)
        chain = await route_queues.resolve(queue)
        if chain is not None:
            own = opencode_qa.for_request(chain, {"workflow": body.workflow})
            quick_no_route = not own.steps
            if chain.is_agent and queue != NIGHTLY_QUEUE:
                capability, body = _on_agent_chain(chain, asked, body)
                wait_s = math.ceil(own.longest_run_ms / 1000)
        if queue == NIGHTLY_QUEUE:
            if not ctx.has_scope(AGENT_SCOPE) or not any(
                    subscription_chain.nightly_allowed(ctx.project, model) for model in NIGHTLY_MODELS):
                raise HTTPException(403, "nightly subscription not available")
            if (body.key_tier != "auto" or body.tools or body.tool_choice or body.terminal_tools
                    or body.workflow != "office.nightly" or (body.labels or {}).get("agent") != "nightly-analyst"
                    or any(m.tool_calls or m.tool_call_id or not isinstance(m.content, str) for m in body.messages)):
                raise HTTPException(400, "nightly-analyst expects office.nightly text without tools or key tier")
        if queue == VIDEO_QUEUE:
            if not ctx.has_scope(AGENT_SCOPE) or subscription_chain.video_problem(ctx.project):
                raise HTTPException(403, "video.recognize is not available to this project")
            if (body.key_tier in ("paid", SUBSCRIPTION_ONLY) or body.tools or body.tool_choice
                    or body.terminal_tools or body.response_format or any(
                        m.tool_calls or m.tool_call_id for m in body.messages)):
                raise HTTPException(400, "video.recognize accepts only a video and optional text")
    capability = capability or "chat:fast"
    if capability not in _JOB_CAPABILITIES:
        raise HTTPException(
            400,
            f"capability={capability} is not available as an async job "
            f"(sync-only or unknown). Async job capabilities: "
            f"{sorted(_JOB_CAPABILITIES)}",
        )
    if not isinstance(ctx, StepanTextCtx):
        _require_capability_scope(ctx, scope_for(capability))  # type: ignore[arg-type]
    try:
        trace_id = resolve_trace_id(body.trace_id, x_trace_id)
        if idempotency_key is not None:
            check_token(idempotency_key, "Idempotency-Key")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    priority = resolve_priority(body.priority, body.labels)
    subscription = subscription_model(body.model)
    if capability in TEXT_ONLY_CAPABILITIES:
        if problem := text_only_problem(body, subscription is not None):
            raise HTTPException(400, problem)
        priority = PRIORITY_BATCH     # mass analytics never jumps interactive work
    client_hash = (payload_hash(ctx.project.id, capability, _client_request(body, queue))
                   if idempotency_key or subscription else None)
    if body.no_shell and subscription is None:
        raise HTTPException(400, "unsupported_for_subscription_model: no_shell")
    if body.no_paid and subscription is not None:
        raise HTTPException(400, "unsupported_for_subscription_model: no_paid")
    if body.strict_provider and subscription is None:
        raise HTTPException(400, "unsupported_for_api_model: strict_provider")
    # Subscription jobs validate their own attachments in subscription_messages.
    _require_image_access(ctx, [m.model_dump(exclude_unset=True) for m in body.messages],
                          check_decode=subscription is None, capability=capability)
    if subscription is not None:
        if not isinstance(ctx, StepanTextCtx) and not ctx.has_scope(AGENT_SCOPE):
            raise HTTPException(403, f"project lacks scope: {AGENT_SCOPE}")
        if not project_allowed(ctx.project.id):
            raise AgentProjectNotAllowed(ctx.project.id)
        # A retry of a known key must not meet config checks that changed since the first submit.
        if (known := await known_job_id(ctx.project.id, idempotency_key, client_hash)) is not None:
            return await _replay(ctx, known)
        _validate_pin(body.model, capability, [*chain_for(capability), subscription.provider])
        if subscription.provider == "codex-sub" and not get_settings().AGENT_SUBSCRIPTION_CODEX_ENABLED:
            raise HTTPException(503, "codex subscription route is not enabled")
        if subscription.provider == "opencode-sub" and not get_settings().opencode_runs:
            raise HTTPException(503, "OpenCode runs are not enabled")
        cli_model = subscription.id.split("/", 1)[1]
        account_id = "owner"      # Codex has a single login; only Claude rotates accounts
        policy = policy_for(ctx.project.id)
        if policy is not None and subscription.provider == "claude-sub":
            candidates = policy.ordered_accounts(PROVIDERS[subscription.provider])
            picked = await pick_account(candidates, PROVIDERS[subscription.provider])
            if picked is None and candidates:
                raise HTTPException(503, "every Claude account of this project is excluded "
                                         "(AGENT_CLAUDE_EXCLUDED_ACCOUNTS)")
            account_id = picked or account_id
        violation = policy_violation(ctx.project.id, cli_model, account_id,
                                     PROVIDERS[subscription.provider])
        if violation:
            raise AgentPolicyViolation(violation)
        if problem := subscription_request_problem(body, capability, subscription.provider):
            raise HTTPException(400, problem)
        if body.tools and not subscription_tools_accepted(subscription.id, ctx.project.id):
            raise HTTPException(503, "subscription client tools are not enabled for this project and model")
        messages = [m.model_dump(exclude_unset=True) for m in body.messages]
        try:
            messages, attachments = subscription_messages(messages)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if attachments and "vision" not in subscription.capabilities:
            raise HTTPException(503, "subscription model input vision is not verified")
        prompt = prompt_for_messages(messages, body.response_format)
        if problem := subscription_prompt_problem(prompt):
            raise HTTPException(400, problem)
        try:
            job_id, created = await create_run(
                project=ctx.project, capability=PROVIDERS[subscription.provider], prompt=prompt,
                task_id="jobs", account_id=account_id, session_id=None, idempotency_key=None,
                wall_timeout_s=1800, idle_timeout_s=300, allowed_tools=[], model=cli_model,
                attachments=attachments,
                client_job={"capability": capability, "provider": subscription.provider,
                            **({"stepan_public": True} if isinstance(ctx, StepanTextCtx) else {}),
                            "model": subscription.id, "response_format": body.response_format,
                            "workflow": body.workflow,
                            "tools": [t.model_dump(exclude_none=True) for t in body.tools or []],
                            "tool_choice": body.tool_choice,
                            "terminal_tools": body.terminal_tools or [],
                            # the CLI ignores it; kept for a later move to an API lane
                            "temperature": body.temperature,
                            **({"key_tier": body.key_tier} if body.key_tier != "auto" else {}),
                            **({"subscription_models": body.subscription_models}
                               if body.subscription_models else {}),
                            **({"no_shell": True} if body.no_shell else {}),
                            **({"strict_provider": True} if body.strict_provider else {})},
                job_idempotency_key=idempotency_key, job_payload_hash=client_hash,
                trace_id=trace_id, labels=body.labels, priority=priority, charge_request=True,
            )
        except RequestCapExhausted:
            # a concurrent submit of this key may have taken the last unit: its run is the answer
            if (known := await known_job_id(ctx.project.id, idempotency_key, client_hash)) is None:
                raise
            return await _replay(ctx, known)
        except RunRejected as exc:
            raise HTTPException(400, str(exc)) from exc
        except IdempotencyConflict as exc:   # lost the key race to a different payload
            raise idempotency_conflict(exc) from exc
        if idempotency_key and not created:
            return await _replay(ctx, job_id)
        response.headers[REQUEST_ID_HEADER] = job_request_id(job_id)
        await wake_worker(PROVIDERS[subscription.provider], job_id)
        return ChatJobSubmitResponse(job_id=job_id, poll_url=f"/v1/jobs/{job_id}", poll_after_s=2,
                                 trace_id=trace_id, labels=body.labels)
    if (known := await known_job_id(ctx.project.id, idempotency_key, client_hash)) is not None:
        return await _replay(ctx, known)
    if quick_no_route:
        raise HTTPException(503, opencode_qa.QUICK_NO_ROUTE)
    _validate_pin(body.model, capability)
    if (body.response_format and body.response_format.get("type") == "json_schema"
            and (problem := json_schema_problem(body.response_format))):   # never parse-only
        raise HTTPException(400, problem)
    if body.key_tier == SUBSCRIPTION_ONLY:
        await _admit_subscription_only(ctx, capability, queue, _client_request(body, queue))
    messages = [m.model_dump(exclude_unset=True) for m in body.messages]
    _validate_media_pin(body.model, capability, messages)
    video_extra = {}
    if queue == VIDEO_QUEUE:
        try:
            messages = await asyncio.to_thread(video_messages, messages)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(503, "video decoder unavailable") from exc
        # Idempotency still identifies the original request. Only the sampled
        # representation goes to the job row, shared by both providers.
        video_extra["idempotency_payload"] = _client_request(body, queue)
    try:
        outcome = await submit_job_ex(
            project=ctx.project, capability=capability,
            messages=messages,
            model=body.model, max_tokens=body.max_tokens, temperature=body.temperature,
            response_format=body.response_format, workflow=body.workflow,
            extra=(({"tools": [t.model_dump(exclude_none=True) for t in body.tools],
                     "tool_choice": body.tool_choice} if body.tools else {})
                   # only when not "auto": the payload hash of existing clients is unchanged
                   | ({"key_tier": body.key_tier} if body.key_tier != "auto" else {})
                   | ({"no_paid": True} if body.no_paid else {})
                   | ({"subscription_models": body.subscription_models}
                      if body.subscription_models else {})
                   | ({"queue": queue} if queue else {})) or None,
            trace_id=trace_id, labels=body.labels, idempotency_key=idempotency_key,
            priority=priority, charge_request=True, **video_extra,
        )
    except IdempotencyConflict as exc:   # lost the key race to a different payload
        raise idempotency_conflict(exc) from exc
    if outcome.replayed:
        return await _replay(ctx, outcome.job_id)
    job_id = outcome.job_id
    response.headers[REQUEST_ID_HEADER] = job_request_id(job_id)
    return ChatJobSubmitResponse(
        job_id=job_id, poll_url=f"/v1/jobs/{job_id}", poll_after_s=2,
        trace_id=trace_id, labels=body.labels, wait_s=wait_s,
    )


_ASR_PRIVATE = {
    "Cache-Control": "private, no-store",
    "X-Broker-Job-Contract": "transcription-keyed-v1",
}


class _TranscriptionJobStatus(BaseModel):
    job_id: int
    status: Literal["pending", "running", "done", "error", "cancelled"]
    poll_url: str
    poll_after_s: int | None = None
    error_code: str | None = None
    text: str | None = None
    provider: str | None = None
    model: str | None = None
    model_served: str | None = None
    cost_usd: float | None = None
    latency_ms: int | None = None


def _asr_key(key: str) -> str:
    try:
        return check_token(key, "Idempotency-Key")
    except ValueError as exc:
        raise HTTPException(422, str(exc), headers=_ASR_PRIVATE) from exc


async def _typed_asr_status(
    project_id: int, *, job_id: int | None = None, key: str | None = None,
) -> _TranscriptionJobStatus:
    row = await transcription_jobs._read_transcription(project_id, job_id=job_id, key=key)
    if row is None:
        raise HTTPException(404, "keyed transcription job not found", headers=_ASR_PRIVATE)
    state, error = row.state, None
    if state == "error":
        error = "transcription_failed"
    elif state == "done" and row.text is None:
        state, error = "error", ("transcript_too_large" if row.too_large else "transcript_unavailable")
    return _TranscriptionJobStatus(
        job_id=row.id, status=state, poll_url=f"/v1/transcribe/jobs/{row.id}",
        poll_after_s=2 if state in ("pending", "running") else None, error_code=error,
        text=row.text if state == "done" else None,
        provider=row.provider, model=row.model, model_served=row.model_served,
        cost_usd=row.cost_usd, latency_ms=row.latency_ms,
    )


def _require_typed_asr_scope(ctx: ProjectCtx) -> None:
    if not ctx.has_scope(scope_for("transcription")):
        raise HTTPException(403, "project lacks scope: llm:audio", headers=_ASR_PRIVATE)


@router.get("/transcribe/jobs/by-key/{key}", response_model=_TranscriptionJobStatus)
async def transcribe_job_by_key(
    key: str, response: Response, ctx: ProjectCtx = Depends(require_project),
) -> _TranscriptionJobStatus:
    _require_typed_asr_scope(ctx)
    item = await _typed_asr_status(ctx.project.id, key=_asr_key(key))
    response.headers.update(_ASR_PRIVATE)
    response.headers[REQUEST_ID_HEADER] = job_request_id(item.job_id)
    return item


@router.get("/transcribe/jobs/{job_id}", response_model=_TranscriptionJobStatus)
async def transcribe_job_status(
    job_id: int, response: Response, ctx: ProjectCtx = Depends(require_project),
) -> _TranscriptionJobStatus:
    _require_typed_asr_scope(ctx)
    item = await _typed_asr_status(ctx.project.id, job_id=job_id)
    response.headers.update(_ASR_PRIVATE)
    response.headers[REQUEST_ID_HEADER] = job_request_id(item.job_id)
    return item


_ASR_SUBMIT_RESPONSES = {
    200: {"model": _TranscriptionJobStatus, "description": "Existing typed job; no new dispatch"},
    409: {"description": "idempotency_key_conflict"},
}


@router.post("/transcribe/jobs", response_model=JobSubmitResponse,
             status_code=status.HTTP_202_ACCEPTED, responses=_ASR_SUBMIT_RESPONSES)
async def transcribe_submit(
    response: Response,
    file: UploadFile = File(...),
    workflow: str | None = Query(None),
    idempotency_key: Annotated[str | None, Header(
        description="Stable key for one audio upload, scoped to this project")] = None,
    key_tier: KeyTier = Query("auto", description="auto | paid | free (docs/api.md Key tier)"),
    ctx: ProjectCtx = Depends(require_project),
) -> JobSubmitResponse | JSONResponse:
    """Compatibility audio queue route. New keyed clients use /v1/transcribe/keyed-jobs."""
    return await _submit_transcription(response, file, workflow, idempotency_key, ctx, key_tier)


@router.post("/transcribe/keyed-jobs", response_model=JobSubmitResponse,
             status_code=status.HTTP_202_ACCEPTED, responses=_ASR_SUBMIT_RESPONSES)
async def transcribe_keyed_submit(
    response: Response,
    idempotency_key: Annotated[str, Header(description="Required stable key for one audio upload")],
    file: UploadFile = File(...),
    workflow: str | None = Query(None),
    key_tier: KeyTier = Query("auto", description="auto | paid | free (docs/api.md Key tier)"),
    ctx: ProjectCtx = Depends(require_project),
) -> JobSubmitResponse | JSONResponse:
    """Idempotent typed admission; pre-upgrade replicas cannot accept this path."""
    return await _submit_transcription(response, file, workflow, idempotency_key, ctx, key_tier)


async def _submit_transcription(
    response: Response, file: UploadFile, workflow: str | None,
    idempotency_key: str | None, ctx: ProjectCtx, key_tier: str = "auto",
) -> JobSubmitResponse | JSONResponse:
    """Shared queue admission and receipt shaping; no transcription in this request."""
    _require_capability_scope(ctx, scope_for("transcription"))
    key = _asr_key(idempotency_key) if idempotency_key is not None else None
    audio = await _read_audio_upload(file)
    extra = {AUDIO_FIELD: base64.b64encode(audio).decode(), "filename": file.filename or "audio.ogg",
             **({"key_tier": key_tier} if key_tier != "auto" else {})}
    if key is None:  # preserve existing unkeyed admission, deduplication, and generic poll URL
        job_id = await submit_job(
            project=ctx.project, capability="transcription",
            messages=[], model=None, max_tokens=0, temperature=0.0,
            response_format=None, workflow=workflow, extra=extra, charge_request=True,
        )
        poll_url = f"/v1/jobs/{job_id}"
    else:
        try:
            outcome = await submit_job_ex(
                project=ctx.project, capability="transcription",
                messages=[], model=None, max_tokens=0, temperature=0.0,
                response_format=None, workflow=workflow, extra=extra,
                idempotency_key=key, keyed_admission=True,
            )
        except IdempotencyConflict as exc:
            raise HTTPException(409, "idempotency_key_conflict", headers=_ASR_PRIVATE) from exc
        if outcome.replayed:
            item = await _typed_asr_status(ctx.project.id, job_id=outcome.job_id)
            return JSONResponse(jsonable_encoder(item), headers={
                **_ASR_PRIVATE, "Idempotent-Replay": "true",
                REQUEST_ID_HEADER: job_request_id(item.job_id),
            })
        job_id = outcome.job_id
        poll_url = f"/v1/transcribe/jobs/{job_id}"
        response.headers.update(_ASR_PRIVATE)
    response.headers[REQUEST_ID_HEADER] = job_request_id(job_id)
    return JobSubmitResponse(job_id=job_id, poll_url=poll_url, poll_after_s=2)


# ─── video — prompt → short clip (Gemini Omni, paid keys only, async) ──────

VIDEO_MAX_PROMPT_CHARS = 4000
# A reference image rides in the job row as base64; 4 MB decoded keeps the row small.
VIDEO_MAX_IMAGE_BYTES = 4 * 1024 * 1024


class VideoJobRequest(BaseModel):
    provider: Literal["gemini", "heygen"] = "gemini"
    prompt: str = Field(min_length=1, max_length=VIDEO_MAX_PROMPT_CHARS)
    duration_s: int = Field(5, ge=VIDEO_MIN_S, le=VIDEO_MAX_S,
                            description="clip length in whole seconds")
    aspect_ratio: Literal["9:16", "16:9", "1:1"] = "9:16"
    resolution: Literal["360p", "720p", "480p", "768p"] | None = Field(
        None, description="Gemini: 360p/720p; HeyGen: 480p/768p")
    image_base64: str | None = Field(
        None, description="optional reference image (first frame / subject), base64")
    image_mime: Literal["image/jpeg", "image/png", "image/webp"] = "image/jpeg"
    image_role: Literal["reference", "first_frame"] = Field(
        "reference", description="HeyGen only: first_frame opens the clip on the image itself; "
                                 "the output then follows the image proportions")
    end_on_image: StrictBool = Field(
        False, description="with image_role=first_frame: the same image also guides the last frame")
    model: str | None = Field(None, description="override the lane model "
                                                "(gemini-omni-1.2-flash by default)")
    workflow: str | None = None
    # docs/api.md "Key tier": video runs on paid keys only, so "free" is rejected.
    key_tier: KeyTier = "auto"
    confirm_paid_generation: StrictBool | None = Field(
        None, description="Required true for a new paid clip on a named video queue")

    @field_validator("key_tier")
    @classmethod
    def _paid_lane_tier(_cls, v: str) -> str:
        return paid_lane(v, "video")

    @field_validator("prompt")
    @classmethod
    def _nonblank(_cls, v: str) -> str:
        if not v.strip():
            raise ValueError("prompt must not be blank")
        return v

    def reference_image(self) -> bytes | None:
        """The decoded reference image, or None; ValueError names what is wrong."""
        if not self.image_base64:
            return None
        try:
            raw = base64.b64decode(self.image_base64, validate=True)
        except ValueError as e:
            raise ValueError("image_base64 is not valid base64") from e
        if not raw or len(raw) > VIDEO_MAX_IMAGE_BYTES:
            raise ValueError(
                f"image must be 1 byte to {VIDEO_MAX_IMAGE_BYTES // (1024 * 1024)} MB")
        return raw


@router.post("/video/jobs", response_model=JobSubmitResponse,
             status_code=status.HTTP_202_ACCEPTED)
async def video_submit(
    body: VideoJobRequest | VivixJobRequest | NamedVivixRequest,
    response: Response,
    ctx: ProjectCtx = Depends(require_project),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    queue: Annotated[str | None, Query(pattern=NAME_RE.pattern)] = None,
) -> JobSubmitResponse:
    """Prompt (+ optional reference image) → short video clip, ASYNC ONLY: returns a
    job_id at once, poll GET /v1/jobs/{id}; a finished job carries `video_base64`.

    Gemini Omni Flash on paid keys carrying `llm:video`. A generation takes tens of
    seconds to minutes, so there is no synchronous variant. A refused prompt ends
    the job in `error` without retries; each finished clip is billed.
    A named video queue pins its model and version at admission. Confirm each new
    paid clip explicitly using confirm_paid_generation and an Idempotency-Key."""
    _require_capability_scope(ctx, scope_for("video"))
    if isinstance(body, NamedVivixRequest):
        if not queue or body.confirm_paid_generation is not True or body.workflow == VIDEO_MCP_WORKFLOW:
            raise HTTPException(422, "A named Vivix job requires a queue and explicit paid confirmation")
        if not idempotency_key:
            raise HTTPException(400, "Vivix requires Idempotency-Key")
        _validate_video_key(idempotency_key)
        client_payload = {"queue": queue, **body.model_dump()}
        digest = keyed_payload_hash(ctx.project.id, "video", client_payload)
        job_id = await known_job_id(ctx.project.id, idempotency_key, digest)
        if job_id is not None:
            response.headers["Idempotent-Replay"] = "true"
        else:
            version = await _named_video_version(ctx, queue)
            job_id = await _named_vivix(ctx, body, version, idempotency_key, client_payload)
        response.headers[REQUEST_ID_HEADER] = job_request_id(job_id)
        return JobSubmitResponse(job_id=job_id, poll_url=f"/v1/jobs/{job_id}", poll_after_s=10)
    if isinstance(body, VivixJobRequest):
        if queue is not None:
            raise HTTPException(400, "The named video queue chooses the Vivix model")
        if not idempotency_key:
            raise HTTPException(400, "Vivix requires Idempotency-Key")
        try:
            check_token(idempotency_key, "Idempotency-Key")
            job_id = await submit_vivix(ctx.project, body, idempotency_key)
        except VivixDisabled as e:
            raise HTTPException(503, str(e)) from e
        except IdempotencyConflict as e:
            raise HTTPException(409, "Idempotency-Key conflict") from e
        except ValueError as e:
            raise HTTPException(400, "Vivix admission refused") from e
        response.headers[REQUEST_ID_HEADER] = job_request_id(job_id)
        return JobSubmitResponse(job_id=job_id, poll_url=f"/v1/jobs/{job_id}", poll_after_s=10)
    if body.workflow == VIDEO_MCP_WORKFLOW:
        raise HTTPException(400, "Workflow reserved for video MCP")
    job_id = (await _submit_named_video(body, ctx, queue, idempotency_key, response)
              if queue is not None else await submit_video_clip(body, ctx, idempotency_key, response))
    response.headers[REQUEST_ID_HEADER] = job_request_id(job_id)
    return JobSubmitResponse(job_id=job_id, poll_url=f"/v1/jobs/{job_id}", poll_after_s=10)


async def submit_video_clip(body: VideoJobRequest, ctx: ProjectCtx, idempotency_key: str | None,
                            response: Response | None = None) -> int:
    """Validate and enqueue a Gemini or HeyGen clip for HTTP and MCP clients. With an
    Idempotency-Key a repeat returns the first job, and marks `response` as a replay."""
    _require_capability_scope(ctx, scope_for("video"))
    model = body.model
    if body.provider == "heygen":
        _require_capability_scope(ctx, HEYGEN_SCOPE)
        if not idempotency_key:
            raise HTTPException(400, "HeyGen requires Idempotency-Key")
        if body.duration_s < 5 or body.resolution not in (None, "480p", "768p"):
            raise HTTPException(422, "HeyGen video requires 5–15 seconds and 480p/768p")
        model = model or HEYGEN_MODEL
    _validate_pin(model, "video", [body.provider])
    payload = video_job_payload(_video_request(body))
    if idempotency_key is not None:
        _validate_video_key(idempotency_key)
        return await _enqueue_keyed_video(ctx, payload, model, body.workflow, idempotency_key, response)
    return await submit_job(
        project=ctx.project, capability="video", messages=[], model=model,
        max_tokens=0, temperature=0.0, response_format=None, workflow=body.workflow,
        extra={VIDEO_FIELD: payload}, charge_request=True,
    )


def _video_request(body: VideoJobRequest) -> VideoRequest:
    if body.provider == "gemini" and (
            body.resolution not in (None, "360p", "720p") or body.aspect_ratio == "1:1"):
        raise HTTPException(422, "Gemini video requires 360p/720p and 9:16 or 16:9")
    if body.end_on_image and body.image_role != "first_frame":
        raise HTTPException(422, "end_on_image requires image_role=first_frame")
    if body.image_role == "first_frame":
        if body.provider != "heygen":
            raise HTTPException(422, "image_role=first_frame requires provider=heygen")
        if not body.image_base64:
            raise HTTPException(422, "image_role=first_frame requires image_base64")
    try:
        image = body.reference_image()
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return VideoRequest(
        prompt=body.prompt, duration_s=body.duration_s, aspect_ratio=body.aspect_ratio,
        resolution=body.resolution or ("768p" if body.provider == "heygen" else "720p"),
        image=image, image_mime=body.image_mime if image else None, provider=body.provider,
        image_role=body.image_role, end_on_image=body.end_on_image)


def _validate_video_key(key: str) -> None:
    try:
        check_token(key, "Idempotency-Key")
    except ValueError as exc:
        raise HTTPException(400, "Invalid Idempotency-Key") from exc


async def _submit_named_video(
    body: VideoJobRequest, ctx: ProjectCtx, name: str, key: str | None, response: Response,
) -> int:
    if body.confirm_paid_generation is not True:
        raise HTTPException(422, "confirm_paid_generation must be true for each named video request")
    if not key:
        raise HTTPException(400, "Named video queues require Idempotency-Key")
    _validate_video_key(key)
    if body.model is not None or body.provider != "gemini":
        raise HTTPException(400, "The named video queue chooses the model and provider")
    payload = video_job_payload(_video_request(body))
    # Internal queue activation must not change the identity of a client retry.
    client_payload = {VIDEO_FIELD: payload, "queue": name, "workflow": body.workflow}
    phash = keyed_payload_hash(ctx.project.id, "video", client_payload)
    if (known := await known_job_id(ctx.project.id, key, phash)) is not None:
        response.headers["Idempotent-Replay"] = "true"
        return known
    version = await _named_video_version(ctx, name)
    step = next((s for s in version.steps if s.provider == "gemini"), None)
    if step is None:
        raise HTTPException(422, "No compatible Gemini prompt step; Vivix requires provider and typed inputs")
    snapshot = {"queue": name, "version": version.version, "timeout_ms": step.timeout_ms}
    return await _enqueue_keyed_video(ctx, payload, step.model, body.workflow, key, response,
                                      snapshot=snapshot, client_payload=client_payload)


async def _named_video_version(ctx: ProjectCtx, name: str) -> QueueVersion:
    if not get_settings().ROUTE_QUEUES_ENABLED:
        raise QueueRefused(503, "route queues are switched off", QUEUES_OFF)
    try:
        version = await route_queues.resolve(name, fresh=True)
    except route_queues.QueueUnavailable as exc:
        raise HTTPException(503, "Could not read route queue") from exc
    if version is None or version.owner_project_id not in (None, ctx.project.id):
        raise QueueRefused(404, f"unknown route queue {name!r}", QUEUE_ABSENT)
    if version.capability != "video":
        raise HTTPException(400, f"queue {name!r} does not serve video")
    return version


async def _named_vivix(ctx: ProjectCtx, body: NamedVivixRequest, version: QueueVersion,
                       key: str, client_payload: dict[str, Any]) -> int:
    # Compatibility is established without network activity. From authorization onwards the
    # selected model is final, even when the provider's outcome is unknown.
    for step in version.steps:
        if step.provider != "vivix" or not step.model:
            continue
        try:
            request = VivixJobRequest(provider="vivix", model=step.model.split("/", 1)[1],
                                      inputs=body.inputs, workflow=body.workflow)
        except ValueError:
            continue
        snapshot = {"queue": version.name, "version": version.version, "timeout_ms": step.timeout_ms}
        try:
            return await submit_vivix(ctx.project, request, key, snapshot=snapshot, client_payload=client_payload)
        except VivixDisabled as exc:
            raise HTTPException(503, str(exc)) from exc
        except IdempotencyConflict as exc:
            raise HTTPException(409, "Idempotency-Key conflict") from exc
        except ValueError as exc:
            raise HTTPException(400, "Vivix admission refused") from exc
    raise HTTPException(422, "No compatible Vivix step for these inputs")


async def _enqueue_keyed_video(
    ctx: ProjectCtx, payload: dict[str, Any], model: str | None, workflow: str | None,
    key: str, response: Response | None, *, snapshot: dict[str, Any] | None = None,
    client_payload: dict[str, Any] | None = None,
) -> int:
    extra = {VIDEO_FIELD: payload}
    if snapshot is not None:
        extra[VIDEO_ROUTE_FIELD] = snapshot
    try:
        outcome = await submit_job_ex(
            project=ctx.project, capability="video", messages=[], model=model,
            max_tokens=0, temperature=0.0, response_format=None, workflow=workflow, extra=extra,
            idempotency_key=key, keyed_admission=True, idempotency_payload=client_payload,
        )
    except IdempotencyConflict as exc:
        raise idempotency_conflict(exc) from exc
    if outcome.replayed and response is not None:
        response.headers["Idempotent-Replay"] = "true"
    return outcome.job_id


def _too_many_waiters() -> HTTPException:
    return HTTPException(
        429, f"too many open long polls for this project (max {job_wait.MAX_WAITERS_PER_PROJECT})",
        headers={"Retry-After": str(job_wait.RETRY_AFTER_S)})


async def _long_wait(ctx: ProjectCtx, ids: list[int], wait: float) -> None:
    try:
        await job_wait.wait_any(ctx.project.id, ids, min(wait, job_wait.MAX_WAIT_S))
    except job_wait.TooManyWaiters as exc:
        raise _too_many_waiters() from exc


@router.get("/jobs/{job_id}", response_model=DeepJobResponse)
async def jobs_poll(
    job_id: int,
    response: Response,
    wait: float = Query(0, ge=0, description="long poll: return as soon as the job is terminal, "
                                             "else the pending state after this many seconds "
                                             "(clamped to 25)"),
    ctx: ProjectCtx = Depends(require_project),
) -> DeepJobResponse:
    row = await get_job(job_id, ctx.project.id, generic=True)
    if row is None:
        raise HTTPException(404, "job not found")
    _require_agent_read_access(ctx, row)
    if wait > 0 and row.status not in job_wait.TERMINAL_STATUSES:
        await _long_wait(ctx, [job_id], wait)
        row = await get_job(job_id, ctx.project.id, generic=True) or row
    response.headers[REQUEST_ID_HEADER] = job_request_id(job_id)
    if isinstance(ctx, StepanTextCtx):
        _require_agent_read_access(ctx, row)
        return _stepan_response(row)
    return _job_response(row, await _row_files(row))


class JobsWaitRequest(BaseModel):
    ids: list[int | str] = Field(min_length=1, max_length=job_wait.MAX_IDS,
                                 description="job ids (int or numeric string), at most 100")
    wait: float = Field(job_wait.MAX_WAIT_S, ge=0,
                        description="seconds to wait for any job to finish (clamped to 25)")


class JobsWaitResponse(BaseModel):
    done: list[DeepJobResponse] = Field(
        description="terminal jobs (done | error | cancelled), each exactly as GET /v1/jobs/{id}")
    pending: list[int] = Field(
        description="the caller's jobs not delivered in `done`: not terminal yet, or `deferred`")
    unknown: list[str] = Field(
        default_factory=list,
        description="ids that are not this project's pollable jobs (foreign, pruned, typed "
                    "speech / keyed transcription, malformed); never retried by the broker")
    deferred: list[int] = Field(
        default_factory=list,
        description="finished jobs (also listed in `pending`) whose results did not fit this "
                    "response: wait for them again or GET /v1/jobs/{id}")


def _job_id_of(raw: int | str) -> int | None:
    try:
        value = int(str(raw).strip())
    except ValueError:
        return None
    return value if value > 0 else None


@router.post("/jobs/wait", response_model=JobsWaitResponse)
async def jobs_wait(body: JobsWaitRequest, ctx: ProjectCtx = Depends(require_project)
                    ) -> JobsWaitResponse:
    """Batch long poll: returns as soon as ANY listed job of the caller's project is
    terminal (all terminal ones are returned, up to the response size budget; the rest are
    `deferred`), or after `wait` s with done=[]."""
    ids: list[int] = []
    unknown: list[str] = []
    for raw in body.ids:
        job_id = _job_id_of(raw)
        if job_id is None:
            unknown.append(str(raw))
        elif job_id not in ids:
            ids.append(job_id)
    rows = await get_jobs(ids, ctx.project.id, generic=True, results=False)
    visible: dict[int, Any] = {}
    for job_id in ids:
        row = rows.get(job_id)
        if row is None:
            unknown.append(str(job_id))
            continue
        try:
            _require_agent_read_access(ctx, row)
        except HTTPException:
            unknown.append(str(job_id))
            continue
        visible[job_id] = row
    pending = [i for i, r in visible.items() if r.status not in job_wait.TERMINAL_STATUSES]
    if body.wait > 0 and pending and len(pending) == len(visible):
        await _long_wait(ctx, pending, body.wait)
        visible.update(await get_jobs(pending, ctx.project.id, generic=True, results=False))
    finished = [i for i, r in visible.items() if r.status in job_wait.TERMINAL_STATUSES]
    deferred = await job_wait.over_budget(finished)
    full = await get_jobs([i for i in finished if i not in deferred], ctx.project.id, generic=True)
    done = [_job_response(full[i], await _row_files(full[i])) for i in finished if i in full]
    return JobsWaitResponse(
        done=done, pending=[i for i in visible if i not in full], unknown=unknown,
        deferred=[i for i in finished if i in deferred])


# ─── Model catalog ──────────────────────────────────────────────────────────


class ClientToolResultIn(BaseModel):
    call_id: str = Field(min_length=1, max_length=128)
    success: bool
    content: str = Field(max_length=MAX_RESULT_BYTES)
    # true: this is the result of a declared terminal output tool; the worker acknowledges it,
    # stops the model turn and finishes the job with empty text instead of another turn
    terminal: bool = False


@router.post("/jobs/{job_id}/tool-results", status_code=status.HTTP_202_ACCEPTED)
async def jobs_tool_result(
    job_id: int, body: ClientToolResultIn,
    ctx: ProjectCtx = Depends(require_project),
) -> dict[str, bool]:
    """Accept one caller-executed result for a pending tool on that caller's job."""
    _require_capability_scope(ctx, AGENT_SCOPE)
    if not project_allowed(ctx.project.id):
        raise AgentProjectNotAllowed(ctx.project.id)
    row = await get_job(job_id, ctx.project.id, generic=True)
    if row is None:
        raise HTTPException(404, "job not found")
    violation = policy_violation(ctx.project.id, row.request.get("model"),
                                 row.request.get("account_id", ""), row.capability)
    if violation:
        raise AgentPolicyViolation(violation)
    try:
        accepted = await submit_result(job_id, ctx.project.id, body.call_id,
                                       body.success, body.content, terminal=body.terminal)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(413, str(exc)) from exc
    except ClientToolConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"accepted": accepted}


@router.get("/usage")
async def usage_endpoint(
    from_: Annotated[date | None, Query(alias="from")] = None,
    to: Annotated[date | None, Query()] = None,
    ctx: ProjectCtx = Depends(require_project),
) -> dict[str, Any]:
    """What this project spent (any project key, no extra scope): the `usage_log` totals the cost
    guard sums for the project caps, for `from` .. `to` (UTC dates, `to` exclusive; default the
    current month), split by capability and by day, plus the caps and today's / this month's spend.
    Flat-rate subscription agent runs are not billed here."""
    today = datetime.now(UTC).date()
    start, end = default_range(today)
    start, end = from_ or start, to or end
    try:
        usage = await project_usage(ctx.project, start, end, today)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    def sums(b: Bucket) -> dict[str, Any]:
        return {"calls": b.calls, "cost_usd": b.cost_usd,
                "tokens_in": b.tokens_in, "tokens_out": b.tokens_out,
                "cache_read_tokens": b.cache_read_tokens, "cache_hit_ratio": b.cache_hit_ratio}

    return {
        "from": usage.start.isoformat(), "to": usage.end.isoformat(), "currency": "USD",
        "total": sums(usage.total),
        "by_capability": [{"capability": b.key, **sums(b)} for b in usage.by_capability],
        "by_day": [{"day": b.key, **sums(b)} for b in usage.by_day],
        "by_workflow": [{"workflow": b.key, **sums(b)} for b in usage.by_workflow],
        "limits": {"daily_cap_usd": usage.daily_cap_usd, "monthly_cap_usd": usage.monthly_cap_usd,
                   "today_usd": usage.today_usd, "month_usd": usage.month_usd},
    }


@router.get("/models", response_model=ModelsResponse)
async def list_models(ctx: ProjectCtx = Depends(require_project)) -> ModelsResponse:
    """Model pins and typed video queue options, including disabled Vivix entries.

    Built from the provider registry — see providers/catalog.py. Pin either an
    `id` (`gemini/gemini-2.5-flash`) or a bare `name` (`gpt-oss-120b`); a name
    served by several providers resolves deterministically (free-tier keys first,
    then fixed provider rank)."""
    auth_available = (await codex_auth_available()
                      if get_settings().AGENT_SUBSCRIPTION_CODEX_ENABLED else False)
    offers = await current_offers()
    data = catalog.listing(ctx.project.id, codex_auth_available=auth_available, offered=offers.offered)
    for record in data:
        if record.get("owned_by") == "gemini" and video_queue_eligible("gemini", str(record["id"])):
            record.update(video_queue_eligible=True, video_queue_active=True)
    enabled = vivix_runtime.get_runtime() is not None
    for model in VIVIX_VIDEO_IDS:
        data.append({"id": model, "name": model.split("/", 1)[1], "object": "model", "source": "broker",
                     "owned_by": "vivix", "billing_type": "api", "available": enabled,
                     "capabilities": ["video"], "output_modalities": ["video"], "price": {"kind": "unknown"},
                     "video_queue_eligible": True, "video_queue_active": enabled, "supports_tools": False,
                     "also_served_by": [], "modalities": ["text", "image", "audio", "video"]})
    return ModelsResponse(data=data)
