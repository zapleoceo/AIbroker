# Providers

Vivix has a [disabled asynchronous video transport foundation](vivix.md), with no
routable models or automatic probes. Personal workspace access and billing remain
unverified; this is not a live video capability or a free provider tier.

LiteLLM SDK does the per-provider HTTP. Our config maps capabilities to
default models.

Source: the provider registry — `src/aibroker/providers/provider_specs/` (`ProviderSpec.defaults` /
`.rotation`); `GET /v1/models` lists the resulting catalog. Dated incident history for
every choice: [history/provider-choices.md](history/provider-choices.md).

`litellm.drop_params = True` is set at import of `providers/litellm_client.py`: the broker sends every
provider the same kwargs (`temperature`, `response_format`, …) and LiteLLM
strips the ones a given provider doesn't support instead of 400-ing. Fixes
cohere, which rejected `response_format`/`temperature` with
`UnsupportedParamsError` on every structured/chat call. On `structured`, cohere
then free-forms (no schema enforcement) → the broker's JSON validation falls it
through; cohere's real value is `chat`, which now works.

## Anthropic on Sonnet 5 (2026-07-02)

`chat:smart`, `chat:code`, `vision`, and **`chat:edit`** on anthropic moved
sonnet-4-6 → `claude-sonnet-5` (anthropic's `ProviderSpec.defaults`). The broker uses the permanent
$2/$10 rate per million input/output tokens (see [pricing](pricing.md)).
Verified live: the key reaches `claude-sonnet-5`, and `litellm.drop_params`
(above) strips the broker's `temperature=0.7` that Sonnet 5 otherwise rejects.
`chat:fast`/`structured` stay on `claude-haiku-4-5` (fast tier, untouched).

`chat:edit` is Stepan's and Stepan2's **Coach** fallback
(`chains.CAPABILITY_CHAINS["chat:edit"] = [gemini, deepseek, anthropic]`) —
fires only after gemini and deepseek both fail. Both projects already reach it
with zero code change: `stepan` runs `llm_backend=broker` (its
`stepan_shared.llm.broker_client.BrokerLLMClient` posts
`/v1/jobs?capability=chat:edit` to this broker) and already carries the
`llm:edit` scope; `stepan2`'s `coach_service.py` does the same via its own
`BrokerLLM` adapter — its project was missing `llm:edit` until 2026-07-02
(added via the same `dash_edit_project` code path, audit-logged). Stepan's own
local routing policy (`stepan_shared/llm/routing.py`) is a *separate*,
provider-direct fallback used only when `llm_backend=local` — it does not
route through this broker and does not see anthropic.

## Prompt caching (2026-07-01, wired end-to-end 2026-07-02)

`apply_prompt_cache(model, messages)` places `cache_control` breakpoints for
providers with **explicit** prompt caching (currently anthropic): up to
`_MAX_CACHE_MARKS` (4) at once, and in practice two kinds — one on the end of
the leading system run (code marks each leading system message, so a stable
persona followed by a variable per-lead block still gets a breakpoint at the
stable/variable boundary) and a rolling one on the end of the conversation so
far, which caches the growing history incrementally. Every breakpoint is
`ephemeral` with `ttl: "1h"` (`_CACHE_TTL`; the default 5-minute entry went cold
between turns). Anthropic bills the 1-hour write at a higher rate than
LiteLLM's price map knows, so `_extended_ttl_write_premium` adds that premium to
the recorded cost. A byte-stable prefix is then billed as a cache
read (~0.1× input cost) after the first write. The marker is harmless when the
prefix varies or is under the provider's minimum cacheable size (silently not
cached). **deepseek** caches automatically server-side (no param); **gemini**
needs its own context-cache lifecycle — neither is marked here. Caching only
helps when the caller (Vera/Stepan) sends a stable system prompt — a
timestamp or per-request ID in the prefix defeats it.

`call_llm`'s `meta` carries `cache_read_tokens` / `cache_write_tokens`
(parsed by `_cache_tokens`, handling both the anthropic and OpenAI usage
shapes) — and now (2026-07-02) it's wired all the way through, not just
computed and discarded:

- `estimate_llm_cost(..., cache_read_tokens=, cache_write_tokens=)` passes
  them to `litellm.cost_per_token`'s `cache_read_input_tokens` /
  `cache_creation_input_tokens` kwargs, so a cache read prices at ~0.1× and a
  cache write at its real (higher) creation rate — before this, every prompt
  token priced flat, over-counting cached calls (safe direction, but not the
  real bill).
- `usage_log.cache_read_tokens` / `cache_write_tokens` (migration 006)
  persist every call's cache activity.
- `run_chat` → `ChatOutcome.cache_read_tokens/cache_write_tokens` → the chat
  `DeepJobResponse` — `/v1/jobs` callers can see their own cache hit rate.
- `/dashboard/projects/{id}` shows a **Prompt cache** KPI card (read/write
  token totals + reuse ratio) for the selected range — hidden entirely when a
  project never touches caching (most calls don't route through anthropic).

| Provider | chat:fast | chat:smart | chat:sales | chat:code | vision | embedding |
|---|---|---|---|---|---|---|
| **cerebras** (keys inactive; no `prefilter`/`translate` since 2026-10-02) | gpt-oss-120b | gpt-oss-120b | — | gpt-oss-120b | — | — |
| **groq** | openai/gpt-oss-120b | openai/gpt-oss-120b | — | openai/gpt-oss-120b | — | — |
| **gemini** | gemini-3.5-flash-lite | gemini-3.5-flash-lite | gemini-3.5-flash-lite | gemini-3.5-flash-lite | gemini-3.5-flash-lite (+ rotation 3.5-flash / 3.1-flash-lite, 2026-12-28) | — |
| **deepseek** | deepseek-flash | deepseek-flash | deepseek-flash | deepseek-flash | deepseek-flash (paid tail, 2026-09-12) | — |
| **openrouter** (not in `chat:fast`/`structured` chains since 2026-10-02) | google/gemma-4-31b-it:free | google/gemma-4-31b-it:free | — | google/gemma-4-31b-it:free | google/gemma-4-31b-it:free | — |
| **anthropic** | claude-haiku-4-5 | claude-sonnet-5 | **claude-sonnet-5** | claude-sonnet-5 | claude-sonnet-5 | — |
| **openai** | gpt-5-mini | gpt-5 | — | gpt-5 | gpt-5-mini | — |
| **mistral** (chained nowhere since 2026-09-12 — free tier at 0 RPM) | mistral-small-latest | mistral-medium-latest (2026-11-21: `mistral-large-latest` is gone upstream) | — | codestral-latest | — | — |
| **cohere** (chained only for `embedding` since 2026-10-02; the chat models are known but not chained) | command-r7b-12-2024 | command-r7b-12-2024 | — | command-r7b-12-2024 | — | embed-english-v3.0 |
| **sambanova** (all 9 keys deleted 2026-10-02 — revoked by SambaNova, `401 invalid_api_key` since 2026-09-28; still chained, holds no keys) | gemma-4-31B-it | DeepSeek-V3.2 | DeepSeek-V3.2 | DeepSeek-V3.2 | gemma-4-31B-it | — |
| **cloudflare** | @cf/openai/gpt-oss-120b | @cf/openai/gpt-oss-120b | — | @cf/openai/gpt-oss-120b | @cf/google/gemma-4-26b-a4b-it (2026-11-21: llava is gone from the Workers AI catalog) | — |
| **nvidia** | — (chat:deep only: nemotron-3-ultra-550b-a55b) | — | — | — | — | — |
| **zai** | glm-5.3-flash (2026-11-21: glm-4.7-flash left the free key's list) | — | — | — | — | — |
| **voyage** | — | — | — | — | — | voyage-4 |
| **heygen** (`video` lane only: heygen-video-1, paid, per-project opt-in; see [heygen-video.md](heygen-video.md)) | — | — | — | — | — | — |
| **vivix** (disabled: no routable model, see [vivix.md](vivix.md)) | — | — | — | — | — | — |

2026-09-12 — model refresh from a live `/models` inventory on our own keys
(details and every measurement in `docs/routing.md`, "2026-09-12"):

- **deepseek → `deepseek-flash`** (DeepSeek-V4.1-Flash, 09-10): the only flash
  model DeepSeek lists on our keys; v4-pro is retired 09-14. Half the price,
  native vision — deepseek is now the paid tail of `vision`. Pricing is
  registered from the registry (`providers/cost.py`; litellm's map lacks the name) at the
  off-peak rate; peak pricing is now weekdays only. The v4-pro big-JSON
  escalation is removed (pro empties the same way on the real prompt).
- **sambanova → `gemma-4-31B-it`** on chat:fast / prefilter / vision: the only
  free model there that is not 429 "high demand" (0 ok / 2087 err in 7 days
  on Llama). JSON (json_object + json_schema) and images verified live.
  **Vision needs `_SambanovaAdapter`** (`providers/adapters.py`): litellm's
  native `sambanova/` provider flattens content lists to strings and silently
  drops the image (the model then answers "please provide the image" with a
  200). Requests carrying an `image_url` block are rerouted to litellm's
  OpenAI-compatible client with `api_base=https://api.sambanova.ai/v1`; text
  stays on the native provider. Pricing/usage keep the `sambanova/…` name
  because `call_llm` prices by its own `model` argument.
- **`downgrade_json_schema`** (`providers/adapters.py`): the deepseek and
  cerebras json_schema → json_object downgrade now inlines the schema as text
  into the last user message instead of dropping it. DeepSeek refuses
  json_object when the prompt lacks the word "json" (400, 30 in one burst on
  the first V4.1 traffic); the inlined schema satisfies that and hands the
  model the required keys.
- **gemini**: `vision` gets its own rotation (3.5-flash-lite / 3.5-flash /
  3.1-flash-lite); 3.5-flash joins the chat rotation. Measured N=3 images,
  N=5 JSON on the real 112k-char sales prompt.
- **mistral** is chained nowhere: every free key returns
  `x-ratelimit-limit-req-minute: 0` (tier switched off). Re-add is one line.

2026-08-16 — two model moves, both driven by live probes rather than release
notes, and one non-move:

- **gemini stays on `gemini-2.5-flash` — 3.7 was shipped and reverted the same
  day.** `_GeminiAdapter` keeps its new model-aware `reasoning_effort` (3.7+
  hard-400s on the MINIMAL level that `"disable"` maps to, so it gets `"low"`);
  that fix is correct and is what a future retry will need. The MODEL move was
  the mistake. It rested on one call per cell against a trivial prompt, where
  3.7 looked strictly better — a flat 9 output tokens and no truncation at
  max_tokens=16. Re-measured at N=10 on a realistic sales-shaped prompt, and
  cross-checked against production, it was worse on every axis:

  | | ok | out | median | p90 | max |
  |---|---|---|---|---|---|
  | 3.7-flash | 7/10 (3 ServiceUnavailable) | 87 | 1495ms | 3101ms | 8017ms |
  | 2.5-flash | 10/10 | 77 | 878ms | 1177ms | 1253ms |

  Production agreed: vision on 3.7 gave 2 ok at 4196ms plus a TimeoutError,
  against 77 ok at 1998ms with zero timeouts on 2.5 over the preceding day.
  The model was three days old and evidently still stabilising. **Re-measure at
  N>=10 on a realistic prompt before moving any lane** — this is the same
  "small-N on one prompt shape doesn't generalise" trap already recorded for
  DeepSeek's v4-pro no-thinking regression, repeated.
- **zai → `glm-4.7-flash`** plus a new `_ZaiAdapter`. The version bump is the
  minor half: GLM defaults to thinking mode and spent the ENTIRE max_tokens
  budget on hidden reasoning, returning an empty body on both 4.5 and 4.7
  (out=64 / text='' at max_tokens=64; out=2 / text='ok' with thinking off).
  That is why 7 live keys served ~15 calls a week — every reply was rejected by
  the empty-body gate. `glm-4.6-flash` does not exist ("Unknown Model").
- **cohere and sambanova were NOT changed.** Both were on the same "upgrade the
  model string" shortlist and both failed it for reasons a model bump cannot
  fix: every cohere key answers `"You are using a Trial key, which is limited"`
  on the OLD and NEW model alike, so the keys are exhausted, not the model; and
  `Llama-4-Maverick-17B-128E-Instruct` returns "not available on SambaNova
  Cloud". Check the key/account before rewriting a model name.

2026-07-16: openrouter's `openai/gpt-oss-120b:free` was DELISTED (404 on
every call) — all its chat lanes + vision moved to
`google/gemma-4-31b-it:free` (instruct non-reasoning, JSON-safe at low
`max_tokens`, 262k ctx, verified live on our keys).

## Which model actually answered (2026-09-13)

`usage_log.model`, the dashboard's model column and the client's `model` field
all carried the **routing** name — `deepseek/deepseek-flash`.
That is the right key for pricing and for every by-model aggregate, but the
owner could not tell from it which model ran, and sometimes it is not even
true:

- `deepseek-flash` is a family name. DeepSeek serves the retired aliases
  `deepseek-v4-flash` and (from 2026-09-14) `deepseek-v4-pro` with
  **DeepSeek-V4.1-Flash**, so a row saying `v4-pro` after that date names a
  model that did not run.
- `local/qwen3vl` (removed 2026-12-23) was a label this broker invented for
  routing; it never left the process. The real model was whichever gguf
  llama-server had loaded.

`providers/model_identity.py:served_model(routed, reported)` answers "what
exactly served this call?" from two sources, in order of authority:

1. a **curated identity** for a routing name whose exact release we verified
   (today: the two DeepSeek aliases → `DeepSeek-V4.1-Flash`). Entries are added
   only with dated evidence — a stale mapping here would put a falsehood in the
   log, so `deepseek-v4-pro` is deliberately absent: it was a different model
   before 09-14 and V4.1-Flash after, and one entry would mislabel one side.
2. the name the **provider itself reported**, when it says more than the
   routing name did. llama-server returns the gguf path (`/models/
   qwen3-vl-4b-Q4_K_M.gguf` → `qwen3-vl-4b-Q4_K_M`), which means a model swap
   shows up in the log with no code change. Measured 2026-09-13: every cloud
   provider simply echoes the name we asked for, and their routing name is
   already the exact model id — an echo is dropped rather than duplicated.

Unknown → `None`, and every caller falls back to the routing name, i.e. exactly
what it showed before. The value is stored per call in `usage_log.model_served`
(migration 011) so history stays truthful even if an alias is later re-pointed,
returned to clients as `model_served`, and shown in the logs table with the
routing name in the tooltip.

## Gemini text-to-speech (speech, 2026-11-11)

`gemini` is the only provider in the `speech` chain. Default model `gemini/gemini-3.8-flash-tts`, the newest non-preview TTS model in the `ListModels` of our keys on 2026-11-11; `gemini/gemini-3.8-flash-lite-tts` is pinnable with `model` as the cheaper option. Transport `gemini_tts` (`providers/gemini_tts.py`, raw HTTP, not LiteLLM): `generateContent` with `responseModalities: ["AUDIO"]` and `speechConfig.voiceConfig.prebuiltVoiceConfig.voiceName` for a prebuilt voice, or `speechConfig.voiceConfig.voice` for a replicated (cloned) voice id `voice_…` (`voice_config` / `is_replicated_voice` in the transport); the output is WAV, 24 kHz mono 16-bit PCM (verified live 2026-11-11). Paid keys only; the decision is recorded in [history/provider-choices.md](history/provider-choices.md). An answered reply with no audio books the usage Google reported, else `$0`.

Queued speech (`/v1/speech/jobs`) treats a direct Google HTTP refusal (400, 401, 402, 403, 404,
413, 422, 429) as unbilled: the attempt books $0, applies the ordinary key penalty and the job
ends with `speech_request_refused`, with no retry on another key. Other failures keep the
hold; see [api.md](api.md). Synchronous `/v1/speech` and the stream are unchanged.

**Not live until the owner approves** (not part of the code change): add scope `llm:speech` to the paid gemini key labelled `demoniwwwe` and to the consuming project (SIM), optionally with a daily cost cap on that key. Until then `/v1/speech` returns `503`.

## ElevenLabs text-to-speech

`elevenlabs` offers Multilingual v2 as an explicit synchronous speech pin. Add its paid
`llm:speech` key in Providers, then call with a voice ID from the associated workspace.
The dashboard model card shows the price per thousand characters. The public landing
provider count describes default routing. The key catalogue also covers explicit pins. The read-only probe
lists models through `xi-api-key` without generating audio.
[ElevenLabs authentication](https://elevenlabs.io/docs/api-reference/authentication).
[Broker speech contract](api.md#elevenlabs-explicit-speech).

## Gemini Live (live, 2026-11-13)

`gemini` is the only provider in the `live` chain. Model `gemini/gemini-3.8-live`, Google's real-time speech-to-speech model launched on 2026-11-11 and the first GA release of Gemini Live (prior releases were preview). Transport `GeminiLiveTransport` (`providers/gemini_live.py`, raw WebSocket, not LiteLLM): bidirectional audio over `BidiGenerateContent`, caller's audio at 16 kHz mono 16-bit PCM little-endian, model's at 24 kHz mono 16-bit PCM little-endian. The session stays open for the duration of the call and is transcribed both directions (caller and model turns). Token cost is split by modality (text vs audio). Paid keys only; the decision is recorded in [history/provider-choices.md](history/provider-choices.md).

**Pinnable alternative (2026-12-06):** `gemini/gemini-4-live` (`model: "gemini-4-live"` in the start message). Google's Gemini 4 Live (released 2026-12-02, preview in the Live API) replaces 3.8 Live with the same setup frame and list prices. The lane default stays `gemini/gemini-3.8-live` until 4 Live has been checked in production calls.

**Not live until the owner approves** (not part of the code change): add scope `llm:live` to the paid gemini key labelled `demoniwwwe` and to the consuming project (SIM), optionally with a daily cost cap on that key. Until then `/v1/live` returns `4503` (4000 + 503).

## OpenAI GPT-Live (live, explicit pin, 2026-12-27)

Model `openai/gpt-live-1.2` (`provider_specs/openai.py`, `model_meta` with `transport: openai_live`, `pricing: per_minute`, `usd_per_minute` 0.05, `media_inputs` `{"video"}`). `openai` is **not** in the `live` chain: the chain stays `gemini` alone. The model is reached only by an explicit `model` pin on `/v1/live` (`live_pin_providers()` adds `openai` through `_EXPLICIT_LIVE` in `routing/chains.py`), so the default Live path is unchanged. Transport `OpenAILiveTransport` (`providers/openai_live.py`, raw WebSocket to `wss://api.openai.com/v1/live/sessions`, not LiteLLM). The upstream session is audio-only PCM at 24 kHz, client delegation and `store: false`; the served model must come back as `gpt-live-1.2`.

Video input uses a broker-owned WebRTC peer (`providers/openai_live_webrtc.py`, `aiortc` added to `pyproject.toml` as `aiortc>=1.14,<2`). `connect_openai_webrtc` creates the upstream session using `webrtc_setup`, connects the trusted sideband, and owns the peer in `OpenAIWebRTCSession`; `CallerAudioTrack` supplies bounded PCM and `CallerVideoTrack` supplies validated, bounded JPEG-derived frames. The caller never receives the upstream SDP or key. Paid keys only, scope `llm:live` on the key and on the project; one key attempt, no fallback. Protocol, caps and close behaviour are in [api.md](api.md), "OpenAI GPT-Live pin"; rates are in [pricing.md](pricing.md).

**Not verified:** no call has been made to the real service. Account entitlement for `gpt-live-1.2` and production access have not been tested. `tests/test_openai_live.py` and `tests/test_openai_live_webrtc.py` cover the native protocol, media frames, key routing, budget and finalization. Real local ICE is tested in CI; the remote provider media path is not yet verified. To go live, the owner must add `llm:live` to a paid `openai` key and to the consuming project; until then `/v1/live` with this pin returns `4503`.

## Gemini Omni video (video, 2026-11-14)

The `video` chain holds `gemini` (the default) and `heygen` (opt-in per project, chosen by the request's `provider`, see [heygen-video.md](heygen-video.md)). Gemini model `gemini/gemini-omni-1.2-flash` (`transport: gemini_video`, `pricing: override`, not registered with LiteLLM). Veo is no longer served on the Gemini API; Omni Flash is Google's named replacement. Transport `GeminiVideoTransport` (`providers/gemini_video.py`, raw HTTP, not LiteLLM): `generate_via_gemini` POSTs the body built by `interaction_body` to `https://generativelanguage.googleapis.com/v1beta/interactions` (`response_format` `type: "video"`, `delivery: "uri"`). A still-running interaction is polled by id; a hosted clip is polled until its file is `ACTIVE`, then downloaded. Inline base64 `data` is accepted too. The whole generation runs under one ceiling, `GEMINI_VIDEO_TIMEOUT_S` (420 s), polled every `GEMINI_VIDEO_POLL_S` (5 s). Input modalities `["text", "image"]`, output `["video"]`; the dashboard lists it under the "Video" capability chip group. Paid keys only; the decision is recorded in [history/provider-choices.md](history/provider-choices.md).

**Live-verified 2026-11-21** with a paid gemini key (job 627633: a 5 s 9:16 720p clip, 38 s, $0.349). Scope `llm:video` must be on the paid gemini key and on the consuming project; without it video jobs cannot find a key.

Errors: every upstream HTTP error is raised as `gemini-video HTTP <status> (...)`, the form `classify_provider_error` reads (a status that follows a keyword such as `HTTP`): a 429 cools the key (rate_limit), a 401/403 marks it dead (auth), and a 400 becomes `VideoRejected` (`gemini-video HTTP 400: ...`). A create (POST `/v1beta/interactions`) answered directly with 400, 401, 402, 403, 404, 413, 422 or 429 is documented by Google as not billed ([billing docs](https://aistudio.google.com/docs/billing), "Am I charged for failed, blocked, or canceled requests?"); the job then books $0. Every other create failure, including 5xx, 408, 409, 499, a redirect, a timeout or a broken connection, has an unknown outcome and keeps its hold. Errors on a poll or download after an accepted create keep the hold as well. See the `/v1/video/jobs` section of [api.md](api.md) for the retry rules.

## Gemini pinned text models (chat:*, structured, 2026-11-21)

`gemini` serves five text models that are **pin-only**: they are never in the default or rotation walk. A caller reaches one with `model=` on any `chat:*` lane or `structured`, e.g. `"model": "gemini-4-neon"` (id `gemini/gemini-4-neon`). All five support native JSON schema. Standard-tier list prices per 1M tokens (input / output / cache read) from Google's pricing page, 2026-11-21, up to 200k context. The Artificial Analysis index is in brackets. Code: `_PINNED_TEXT_MODELS` in `providers/provider_specs/gemini.py`; scores in `providers/model_scores.py`.

- `gemini/gemini-4-neon` ($3.00 / $15.00 / $0.15, index 61): paid keys only. It thinks about 200 tokens even at reasoning "low", so callers need `max_tokens` of at least about 1024.
- `gemini/gemini-4-carbon` ($2.00 / $10.00 / $0.10 through 2026-11-30, $4 / $20 / $0.20 from 2026-12-01, index 60): paid keys only. Very slow, 40-110 s per call live, and the broker's per-call timeout is 60 s, so it can time out.
- `gemini/gemini-4-hydrogen` ($1.50 / $7.50 / $0.075, index 54): GA, free tier exists.
- `gemini/gemini-4-argon` is no longer in the code catalog (2026-12-28): Google redirects the retired id to Carbon. Use an explicit current pin; there is no broker-side alias.
- `gemini/gemini-3.8-flash` ($0.75 / $3.75 / $0.075 through 2026-12-31, $1.50 / $7.50 / $0.15 from 2027-01-01, unscored: no AA row): free tier exists.

A pinned walk tries free-tier keys first. On the three paid-only models a free key answers 429 (quota "limit 0"); the per-(key, model) cooldown parks that pair and the walk falls through to the paid key. `gemini-3.7-flash` is not added: Google serves it as `gemini-3.8-flash` and its pricing page no longer lists it.

## Gemini image generation (image, 2026-11-21)

`gemini` is the only provider in the `image` chain. Models, all Standard-tier prices per 1M tokens from Google's 2026-11 pricing page: `gemini/gemini-3.1-flash-image` (default, "Nano Banana 2", $0.50 in / $60 out), `gemini/gemini-3-pro-image` ("Nano Banana Pro", $2.00 in / $120 out) and `gemini/gemini-3.1-flash-lite-image` ("Nano Banana 2 Lite", $0.25 in / $30 out, not tuned for several references). They are registered in `provider_specs/gemini.py` (pricing override, transport `gemini_image`). `GET /v1/models` shows them with `capabilities: ["image"]`, `modalities: ["text", "image"]` and `output_modalities: ["image"]`; the dashboard lists them under the "Images / Картинки" chip.

Transport `GeminiImageTransport` (`providers/gemini_image.py`, raw HTTP, not LiteLLM): `generate_via_gemini` POSTs the body built by `image_body` to `https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent`. References go first as `inline_data` parts, then the prompt text. `generationConfig` is `{responseModalities: ["IMAGE"], imageConfig: {imageSize, aspectRatio?}}`. The call takes an `ImageRequest`, and `generate_image` (`providers/transport.py`, Protocol `ImageTransport`) dispatches to it. Upstream accepts up to 14 references (4 character and 10 object); the broker caps a request at 8. A refused prompt is raised as `ImageRejected`. A bad or expired key is also HTTP 400 at Google; `generate_via_gemini` raises a plain `RuntimeError` only when the JSON body's `error.details[].reason` is `API_KEY_INVALID` (`is_bad_key`), so the job tries the next paid key. Any other 400 is `ImageRejected`.

Cost (`image_cost`, pre-call estimate `estimate_image_cost`): prompt tokens x input price + (candidate + thought tokens) x image output price, an upper bound from the reported usage. An answered call with no image still books the usage Google reported (no size-table fallback); without usage it books `$0`. Image output tokens: 1120 at 1K, 1680 at 2K and 2520 at 4K for `gemini-3.1-flash-image` (about $0.067 at 1K); 1120 at 1K and 2K and 2000 at 4K for `gemini-3-pro-image` (about $0.134 at 1K). Timeout `GEMINI_IMAGE_TIMEOUT_S` (180 s, `config.py`); a timeout is a `RuntimeError`, so it does not cool the key. Paid keys only with scope `llm:image`; the service is `run_image` (`services/image_service.py`, see [api.md](api.md#v1imagesjobs--prompt--image-2026-11-21)).

Live-verified 2026-11-21: two PNG references and a prompt gave a 768x1376 JPEG (9:16, 1K) in 8.4 s, with 544 prompt and 1429 candidate tokens (about $0.086).

**Vision media (2026-11-21).** The gemini vision models also read inline video and PDF (`GEMINI_MEDIA_INPUTS` in `providers/media_inputs.py`, `ModelSpec.media_inputs` in `providers/registry.py`). Other vision models are skipped for such requests; `gemini_media_messages` rewrites video blocks to litellm `file` blocks. Details in [api.md](api.md) Vision.

## Catalog refresh 2026-11-21 (pin-only models, changed defaults, upstream facts)

Upstream model lists were fetched with the broker's own keys, except anthropic, openai, cerebras and sambanova, which have no active broker key: their entries come from the official docs. **Pin-only** models are never in a default, a rotation or an unpinned walk; a caller reaches one with `model=` (see [api.md](api.md), "Pinning a model"). A pin on a chat-family lane may be served by any provider that registers a chat-family model (`pin_chain_for`, [routing.md](routing.md), 2026-11-21). Prices are per 1M tokens (input / output) and are in [pricing.md](pricing.md).

Pin-only models per provider (ids are `provider/model`):

- **anthropic** (official docs; all read images; native JSON schema): `claude-fable-5-2`, `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5`.
- **openai** (official docs; read images; `gpt-6.2-astra` documents json_schema, the others leave it unset): `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-terra`, `gpt-6-luna`.
- **cerebras** (public catalog; no active key): `qwen-3.8-27b`, chat:fast / smart / code and structured.
- **sambanova** (official docs; all labelled Preview; no active key): `GLM-5.3` (text only), `MiniMax-M3.1-Flash` (image and video input). `DeepSeek-V3.2` is kept although the docs no longer list it: it is the pinned chat:smart / sales / code model.
- **groq**: `openai/gpt-oss-20b` and `qwen/qwen3.8-27b` (json_schema listed in Groq's structured-outputs docs; qwen3.8 reads images upstream but groq is not in the vision chain). `gpt-oss-safeguard-20b` is a guard model and is skipped.
- **mistral**: `ministral-14b-latest` and `ministral-3b-latest` (vision input; no `vision` lane). Prices from LiteLLM's map.
- **cohere**: `command-a-plus-05-2026` (vision input, reasoning) and `command-a-03-2025`. Cohere's `/v1/models` exposes json_schema under `features`.
- **deepseek**: `deepseek-v4-pro` (off-peak prices; peak is 2x). The `/models` endpoint returns only `deepseek-flash` and `deepseek-v4-pro`.
- **nvidia** (`nvidia_nim/…`, chat:deep only, credits-based free tier, no LiteLLM price): `moonshotai/kimi-k3.1-pro`, `mistralai/mistral-large-4-1t-a52b`, `nvidia/nemotron-3.5-super-vl-120b-a12b`, `nvidia/nemotron-3.5-lightning-30b-a3b`, `google/gemma-4-31b-it`, `minimaxai/minimax-m3.1-flash`.
- **cloudflare** (`@cf/…`): `google/gemma-4-26b-a4b-it` (vision; LiteLLM price), `openai/gpt-oss-20b` (LiteLLM price), `qwen/qwen3.8-27b` (vision), `thinkingmachines/inkling-2-small` (vision), `zai-org/glm-5.3` and `deepseek-ai/deepseek-v4.1-flash-1017` (vision). The last three, `inkling-2-small`, `glm-5.3` and `deepseek-v4.1-flash-1017`, need the Workers Paid plan. The pins price from the Workers AI model catalog `price` property.
- **openrouter**: `anthropic/claude-fable-5.2`, `anthropic/claude-sonnet-5.5`, `anthropic/claude-haiku-5.5`, `openai/gpt-6.2-sol`, `google/gemini-4-hydrogen`, `qwen/qwen4-max`, `deepseek/deepseek-v4.1-flash-1017`, `moonshotai/kimi-k3.1-pro`, `z-ai/glm-5.3`, `mistralai/mistral-large-4-0` (paid key), and the `:free` models `inclusionai/ling-3.2-flash:free`, `particle-ai/particle-1:free` and `nvidia/nemotron-3.5-super-vl:free`. Prices are OpenRouter's public `/api/v1/models` fields, checked 2026-11-21.
- **gemini**: see "Gemini pinned text models" above.

Changed defaults, only where the old model left upstream:

- **zai** `chat:fast` and `prefilter` default `glm-4.7-flash` -> `glm-5.3-flash` (`glm-4.7-flash` and `glm-4.5-flash` are gone from the free key's list; the probe model is `glm-5.3-flash` too). Booked as free: the key is the free tier, though Z.ai lists $0.15 in / $0.50 out per 1M.
- **cloudflare** `vision` default `@cf/llava-hf/llava-1.5-7b-hf` (gone from the catalog) -> `@cf/google/gemma-4-26b-a4b-it`.
- **mistral** `chat:smart` default `mistral-large-latest` (gone from `/v1/models`) -> `mistral-medium-latest` (Medium 3.5, $1.50 / $7.50).
- **openrouter/moonshotai/kimi-k3** price fixed: $0.192 in / $16 out per 1M (was $0.45 / $15).

Upstream facts worth knowing:

- **OpenAI**: `gpt-5` and `gpt-5-mini` shut down 2026-12-11, and `gpt-4o-mini` on 2027-01-14. The current defaults and the probe still use them. Follow-up needed before 2026-12-11: move the defaults and the probe to a live model.
- **OpenRouter**: `typesafe/jev-1.13` and `inception/mercury-decide:free` are live but not listed by `/models`; they are not added.
- **Gemini**: `gemini-3.7-flash` is served as `gemini-3.8-flash` and is not added. One free gemini key returned 401 during the refresh and is out of rotation until it is replaced.
- **DeepSeek**: `/models` returns only `deepseek-flash` and `deepseek-v4-pro`.
- **Cohere**: `/v1/models` exposes json_schema under `features`.
- **SambaNova**: every model is labelled Preview in the docs.

## Adding a new provider

One registry entry — see [how-to-add-provider.md](how-to-add-provider.md).

Raw HTTP transports (decisions, Gemini ASR, image, speech and speech stream, video create) read a response body only from a 2xx answer. A redirect or any other status is an error, whatever its body says, so the body is never parsed as a result.

## Health probes

The monitor container sweeps every `MONITOR_INTERVAL_S` (600s), but the
cadence per key is **adaptive** (`monitor._should_probe`, 2026-07-12) —
probing every key every sweep was ~10.8k real completions/day on liveness
alone:

- **dead or in-cooldown keys** — probed every sweep (their state is the
  one in question; auto-revive depends on it);
- **alive keys** — only every 6th sweep (`_ALIVE_PROBE_EVERY_N`,
  ≈ once/hour);
- **alive keys of micro-quota providers** (effective req/day quota —
  manual > discovered > `PROVIDER_QUOTAS` seed — under
  `_MIN_RPD_FOR_LIVE_PROBE=200`) — **never live-probed**: sambanova's
  20 req/day meant probes alone exceeded a key's daily quota, and gemini
  free lost ~10% of budget to probing. Their dead/cooldown keys are still
  probed — reviving is worth one call.

Verdicts:

| Verdict | Trigger | Action |
|---|---|---|
| `alive` | 2xx | `is_alive=true`, `error_count=0`, clear Telegram alert |
| `cooldown` | 429 | `cooldown_until` per the provider's signal or the adaptive backoff, probe default 5 min (also `is_alive=true` — a 429 proves the credential works) |
| `dead` | 401/403, "insufficient balance", "payment required" | `is_alive=false`, alert TG |
| `neterr` | TCP/TLS failure | no-op, retried next tick |
| `skip` | unprobeable key (no probe configured, or a cloudflare key missing its `account_id`) | no-op — key state left exactly as real traffic set it |
| `unknown` | any other error answer (400 bad request, 404 retired probe model, 5xx outage) — "inconclusive", dashboard chip | no-op — not proof of life, so a dead key stays dead and a live key stays live |

The `skip` verdict is 2026-07-16: the old default mapped "unprobeable" to
`alive`, which force-revived a dead/revoked key every sweep — an eternal
pick→fail→dead→revive flap. A **cloudflare probe** was added the same day
(account-scoped `api_base` — the account ID rides in the URL path, so a
key without `account_id` can't be probed at all and gets `skip`).

When `is_alive` flips true → false, the monitor sends a Telegram alert via
`@aibzapleo_bot`. When it flips back → false → true, a recovery message
goes out. Throttle: state files in `/var/lib/aibroker/`, alerts skipped
within 30 min of the last for the same key.
