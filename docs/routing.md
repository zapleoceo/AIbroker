# Routing, scopes & cost guard

> **2026-10-03 (core refactor — read this first).** The dated notes below were
> written against the old scattered tables. They are history; the *current* homes are:
>
> | old name in the notes below | now |
> |---|---|
> | `DEFAULT_MODEL`, `MODEL_ROTATION`, `models_for`, `model_for` | `ProviderSpec.defaults` / `.rotation` (`providers/registry.py`, data in `providers/provider_specs/`) |
> | `COOLDOWN_BASE_S` | `ProviderSpec.cooldown_base_s` |
> | `PROVIDER_QUOTAS` | `ProviderSpec.quota` |
> | `SEED_MAX_REQUEST_TOKENS` | `ProviderSpec.max_request_tokens` |
> | `_PROBES` (health_probes) | `ProviderSpec.probe` (`ProbeSpec`) |
> | `_PROVIDER_RATE_LIMIT_SIGNS` / `_AUTH_` / `_MONTHLY_` | `ProviderSpec.rate_limit_signs` / `.auth_signs` / `.monthly_signs` |
> | `JSON_UNRELIABLE_PROVIDERS`, `JSON_INCAPABLE_PROVIDERS` | `ProviderSpec.json_reliability` |
> | `PAID_PROVIDERS` | `ProviderSpec.paid` (`registry.paid_providers()`) |
> | `_CACHE_STICKY_PROVIDERS` | `ProviderSpec.cache_sticky` |
> | `_MAX_KEYS_BY_PROVIDER` | `ProviderSpec.max_keys` |
> | `litellm_adapter.py` | split: `litellm_client.py`, `cost.py`, `prompt_cache.py`, `gemini_asr.py`, dispatch in `transport.py` |
> | `_run_attempt`, `_reserve_or_block`, `_handle_attempt_failure`, `_penalize`, `_record_error` | the one template in `services/attempt.py` |
> | the old prefix-based pin resolver / "a pinned model stays on its own provider" | exact pinning via `providers/catalog.py` (below) |
> | `selector._affinity`, `note_affinity_shared` | `routing/affinity.py` |
>
> What did NOT change: chain order (`routing/chains.py` is still the policy), the cost
> guard, cooldown resolution, circuit breakers, the JSON gate, the paid-tail escalation.
> The incident history that used to live in code comments is in
> [history/provider-choices.md](history/provider-choices.md) and
> [history/llm-service-tuning.md](history/llm-service-tuning.md). Adding a provider/model:
> [how-to-add-provider.md](how-to-add-provider.md).

> **Migration 042 (owner model table).** The models a process serves are read from `broker_models`
> and `broker_providers` and laid over `ProviderSpec` (`providers/model_table.py`); the code's lists are
> the seed and the fallback. Switching a model off moves its lane's default to the next rotation model,
> drops its queue steps when a queue is read, and makes a pin fail with 400. A model added by the owner
> needs no release. See [model-table.md](model-table.md).

> **2026-10-03 (exact pinning).** A pinned `model` now resolves through the catalog
> (`providers/catalog.resolve_pin`): routing id or bare canonical name -> the ordered
> `(provider, model)` targets that serve it (ranked: free providers by `ProviderSpec.rank`,
> paid last). `run_chat` walks them as `_pinned_steps`: **free-tier keys of every candidate
> first, then paid keys**, one fixed order, no rotation, no reshuffle. The free pass of a pinned walk (and the degraded free-only tail) includes `trial`-tier keys as well as `free`. Unknown model or a
> lane it cannot serve -> `UnknownModel` -> **HTTP 400 with suggestions** at submit (a job
> queued before a registry change fails terminally instead of retrying). This replaces the
> 2026-09-26 behaviour below ("a pinned model stays on its own provider": qualified ids
> restricted the walk, bare names were applied to whatever the chain reached, unknown ids
> were forwarded to the provider). The 2026-09-26 incident stays the reason a pin never
> crosses a provider's key.

> **2026-11-21 (pin chain for chat-family lanes).** A pinned `model` on a chat-family lane
> (`chat:*`, `structured`, `prefilter`, `translate`) is no longer limited to the lane's own
> chain. `routing/chains.py:pin_chain_for(capability)` gives the providers allowed to serve
> the pin: the lane's own chain first, then the providers of the other chat-family lanes,
> then any provider that registers a chat-family model (mistral, cohere: in no chat walk).
> `CHAT_FAMILY` is defined there and `providers/catalog.py` imports it. Unpinned walks still
> use `chain_for` and are unchanged, so the fallback order of every lane is the same as
> before. A pin is the caller's explicit choice; the no-crossing rule of 2026-09-26 is kept
> for keys (a pin still runs on one provider's own keys) and for the JSON filter (zai stays
> out of JSON requests). Pin-only models (never in any walk) are listed in `docs/providers.md`
> ("Catalog refresh 2026-11-21").

> **2026-10-03 (cache affinity for all capabilities).** `routing/affinity.py` extends the
> per-(project, provider) key pin (kept, same TTL) with a ROUTE pin: `(project_id, workflow
> or '', capability, pinned model or '') -> (provider, model, key_id)`, TTL
> `AFFINITY_TTL_S` (default 7200 s), stored through `shared_state` (Redis, fail-open) with an
> in-process fallback. `run_chat` puts a one-attempt "affine leg" (`pick_and_reserve(...,
> only_key_id=...)`, same availability filters) in front of the walk; if that key is cooling /
> capped / errored the normal walk follows and the success re-pins both layers
> (`attempt.run_attempt` -> `affinity.note_success`). Guards: the target must still be one of
> the walk's shaped steps (tool/size/JSON/pin filters applied), a PAID target never jumps a
> free head (this keeps the 2026-07-12 "provider-level affinity — deliberately NOT built"
> concern about free-tier economics intact for exactly that case) and the leg refuses a paid
> key where the walk heads with a free provider. A stable `prompt_cache_key` derived from the
> same family is sent where documented (`ProviderSpec.cache_key_param`).

> **2026-11-22 (cache affinity per prompt prefix).** The ROUTE pin key is now `(project_id, workflow or '', capability, pinned model or '', prefix) -> (provider, model, key_id)`. `prefix` is `affinity.prefix_fingerprint(messages)`: a 16-hex sha256 of every system message in full plus the first `PREFIX_CHARS` (4096) characters of the conversation before the last message. It is `''` when there is no prefix (a lone user message); such requests keep the 2026-10-03 workflow-level key unchanged. `lookup_route`, `note_route` and `note_success` take `prefix`; `run_chat` computes it once per request and `Attempt.prefix` carries it to the success re-pin. The provider `prompt_cache_key` (`cache_key_for`: openai/mistral/cerebras `prompt_cache_key`, openrouter `session_id`) includes the same fingerprint. Effect: parallel requests with different system prompts (e.g. several SIM personas in workflow `sim-reply`) each keep their own pin instead of overwriting one shared pin, and the same persona keeps landing on the key whose provider-side cache is warm, moving on only when that key is cooling, capped or erroring. Motivation: Gemini's implicit cache is per API key (usage_log showed 73-75% cache_read on one key against 0-30% when a workflow rotated across free keys). Trade-off: Gemini FREE keys have small per-model daily quotas, so a pin on a free key breaks at 429 and the walk re-pins; `key_tier: "paid"` keeps a request family on the single paid key. `GET /v1/usage` now reports `cache_read_tokens` and `cache_hit_ratio` per bucket; client-side tips are in [api.md](api.md#prompt-caching-tips-2026-11-22).

> **2026-07-16 (dashboard: hard-capped keys show "day cap", not "alive")**: a
> key whose per-key day cost cap (`daily_cost_used_usd ≥ daily_cost_cap_usd`)
> or day request limit (`daily_used ≥ daily_limit > 0`) is spent rendered as
> "alive" even though `pick_and_reserve` skips it until midnight UTC — the
> operator couldn't see why traffic fell through to the next provider. New
> status between alive and cooldown: **"day cap" / «лимит дня»** (warn class).
> Freshness mirrors `FRESH_DAILY_*_SQL`: a `daily_reset_at` from a previous
> day means the counter is stale and reads 0 → the key renders alive again.

> **2026-07-16 (request bounds: max_tokens / temperature)**: `ChatRequest` and
> `DeepRequest` accepted any `max_tokens`/`temperature`. An oversized
> `max_tokens` inflates the cost guard's worst-case reservation
> (`estimate_llm_cost(model, est_tokens, max_tokens)`), which silently knocks
> every capped paid key out of the chain — the paid tail vanishes and the
> request 503s with usable keys idle (found 2026-07-16). Now bounded at the
> schema: chat `max_tokens` 1–16384, deep 1–32768, `temperature` 0.0–2.0 —
> out-of-range submits get a 422 instead of starving the tail.

> **2026-07-16 (zai excluded from JSON chains)**: zai has ZERO
> `response_format` support (drop_params strips it silently), so every
> JSON-shaped request to it is a 100%-guaranteed billed-but-unusable body —
> deprioritizing (2026-07-05) wasn't enough: measured 44 InvalidJSON/45min as
> JSON traffic overflowed to the chain tail. New
> `JSON_INCAPABLE_PROVIDERS = {"zai"}`: `deprioritize_for_json` now DROPS
> these from the effective chain on JSON requests (JSON_UNRELIABLE_PROVIDERS
> keep the demote-only behaviour), and zai is removed from `prefilter`
> (always-JSON). Plain-text chat still reaches zai unchanged.
>
> **2026-09-07: groq joined `JSON_UNRELIABLE_PROVIDERS`.** The old note that groq
> stays reliable thanks to its grammar-constrained JSON mode is now the problem:
> that mode rejects our schema server-side — `400 Failed to validate JSON. Please
> adjust your prompt`, a BadRequestError, so it never showed as InvalidJSON in our
> gate. Measured over 7 days on all four groq keys: structured 553 ok / 383
> rejected (41% wasted), chat:fast 2203 ok / 258 rejected — 641 guaranteed-failed
> attempts a week. groq is sunk for JSON requests, not dropped; plain-text groq
> traffic is untouched.

> **2026-07-16 (voyage-4 price registered with LiteLLM)**: LiteLLM's pricing
> map has no `voyage/voyage-4` entry, so every embed cost estimate logged
> "no LiteLLM pricing … cost recorded as 0" (spam) and a PAID voyage key
> would bill $0 forever — its daily cost cap blind. `litellm_adapter` now
> calls `litellm.register_model` at import with the list price ($0.06/M
> input, $0 output, mode=embedding). Free-tier voyage keys still bill $0 via
> the `tier` check in `_billed_cost`.

> **2026-10-04 (billing-dead keys no longer auto-revived by a list probe)**: gemini's
> health probe is the free `models.list` endpoint, which returns 200 for a key with
> depleted prepayment credits — so the monitor revived paid gemini key 16 every ~10 min
> (`key.dead` in audit_log every sweep), real traffic then hit it and failed with
> HTTP 402. Fix: `ProviderSpec.billing_probe` (a 1-token generation; gemini,
> openrouter, mistral, cohere) is used instead of `probe` for **paid keys and for keys
> whose `last_error` is a billing error** (`provider_errors.is_billing_error`,
> `monitor._needs_billable_probe`); free keys keep the cheap list probe. The probe
> also maps a billing body on any status (400/402/429) to `dead` ("no funds") rather
> than `cooldown`, so a "credits depleted" 429 cannot revive a key either. Providers
> whose normal probe is already a generation are unchanged. Tests:
> `tests/test_health_probes.py`.

> **2026-07-16 (cloudflare health probe + neutral "skip" verdict)**: cloudflare
> had no `_PROBES` entry, and `probe_with_headers` defaulted an unprobed
> provider to `("alive", 0, "no probe configured")` — so the monitor
> force-revived dead cloudflare keys on EVERY sweep (`is_alive=True`,
> `last_error` wiped) and a dead/revoked key flapped pick→fail→dead→revive
> forever. Two fixes: (1) a real cloudflare probe (chat completion on
> `@cf/openai/gpt-oss-120b`, `max_tokens=1`) — it needs the key's
> account-scoped URL, so `probe`/`probe_all` now thread each key row's
> `account_id` through (monitor passes it; a cloudflare key without one is
> unprobeable); (2) an unprobeable key now returns the neutral verdict
> **`skip`**, which the monitor treats as "leave state unchanged" instead of
> force-alive — a dead key of an unprobed provider stays dead until real
> traffic or an operator proves otherwise.

> **2026-12-12 (inconclusive probe answers no longer read as alive)**: a key
> health probe that gets an unrecognised error answer (400 bad request, 404
> retired probe model, 5xx outage) used to return `alive`, so the monitor
> revived dead keys and wiped their `last_error`. It now returns the verdict
> **`unknown`** (dashboard chip "inconclusive"), and the monitor leaves such a
> key exactly as it was: a dead key stays dead, a live key stays live.

> **2026-07-16 (openrouter chat model delisted)**: `openai/gpt-oss-120b:free`
> now 404s on OpenRouter (48 NotFoundErrors/75min; same fate as
> llama-3.2-vision) — its whole chat presence was dead, shortening every chat
> chain and spiking "no provider available" during free-pool saturation waves.
> All openrouter lanes (chat:fast/smart/code, prefilter, structured, and the
> health probe) moved to `google/gemma-4-31b-it:free` — live-verified on our
> keys, instruct non-reasoning, 262k ctx.

> **2026-07-16 (record_usage in one round-trip on Postgres)**: `record_usage`
> ran an `INSERT INTO usage_log … RETURNING id` and then a separate
> `UPDATE api_keys` counter bump — same session/transaction, but two
> round-trips on a statement that runs once per attempt (~60-100k/day). On
> Postgres both now fold into a single data-modifying CTE
> (`WITH ins AS (INSERT … RETURNING id), upd AS (UPDATE … RETURNING 1)
> SELECT id FROM ins`). The `_recover_set_sql` success-reset and the
> `FRESH_DAILY_*` lazy-reset semantics are byte-identical (the SET clause is
> the same string), and `@retry_terminal_write` still wraps the whole call.
> SQLite (the test gate) allows only SELECT inside `WITH`, so a dialect branch
> keeps the old two-statement path there — covered by
> `tests/test_record_usage_portable.py`, which runs on BOTH dialects (the
> Postgres job exercises the CTE, the SQLite gate the fallback). Success:
> 2 sessions/3 statements → 2/2; failure (with the single-session penalty
> below): 4 sessions/5 statements → 3/4.

> **2026-07-16 (single-session penalty path)**: `_penalize`'s rate-limit branch
> used to open one DB session for the adaptive-backoff COUNT
> (`cooldown.adaptive_cooldown`) and ANOTHER for the cooldown UPDATE
> (`selector.mark_cooldown`) — 2 sessions per penalty on a path that fires on
> every failed provider attempt (60-100k picks/day makes failed attempts the
> dominant DB load after the saturation aggregate fix). Now `_penalize` opens
> ONE `get_session()` and threads it down via a new optional
> `session: AsyncSession | None = None` kwarg on `cooldown_until` /
> `adaptive_cooldown` / `mark_cooldown` (default `None` keeps every existing
> caller and test unchanged — they still self-open). Cooldown math and error
> classification untouched. If the cooldown resolve fails, the session is
> rolled back (a failed statement aborts the Postgres tx) and the flat 5-min
> fallback UPDATE still lands in the same session. A failed attempt drops from
> 4 sessions/5 statements to 3/4 (pick + penalty + error row); `mark_dead`
> (auth path) was already a single statement/session and `record_usage` retries
> independently under `@retry_terminal_write` (re-running it inside a shared
> aborted tx would be wrong), so neither was merged in.

> **2026-07-16 (selector state shared via Redis)**: the cache-affinity map and
> saturation verdict below are now cross-worker/cross-node through
> `routing/shared_state.py` (fail-open — no `REDIS_URL` / Redis down = the old
> in-process dicts); see **Shared selector state** in
> [architecture.md](architecture.md).

> **2026-07-12 (prompt-cache: mark every leading system message)**:
> `apply_prompt_cache` used to put a `cache_control` breakpoint on only the
> FIRST system message. Stepan sends its static prefix as one or more leading
> system messages, so everything after the first one billed at the full input
> rate on every call. Now every message in the contiguous leading
> `role=="system"` run (str, non-empty content) is marked, capped at
> `_MAX_CACHE_MARKS=4` (anthropic's breakpoint limit); the run stops at the
> first non-system message, non-str/list content stays untouched, and the
> function remains a no-op for non-anthropic providers.
>
> **2026-07-23 (prompt-cache: cache the HISTORY too, not just the system
> prefix)**: the placement above wasted breakpoints and never cached the
> dialogue. A breakpoint prefix-caches *everything before it*, so marking each
> leading system message separately cached nothing extra — meanwhile the
> conversation history was re-billed at full input price on **every turn**.
> **2026-07-24 — CORRECTION, the "one breakpoint" idea below was WRONG in
> production.** A breakpoint caches everything before it, so collapsing the
> per-system-message marks into one terminal mark looked free. It is only free
> while the ENTIRE leading system run is stable. Stepan's is not:
>
> ```
> system[0] = 78,938 chars  — stable persona + catalogue (identical every call)
> system[1] =    465-843    — per-lead LEAD DOSSIER (unique per lead)
> ```
>
> The terminal mark therefore put the VARIABLE dossier inside the cache key, so
> no two leads ever shared an entry and the 78,938-char stable part was never
> cached at all. Measured in production 12h after it shipped: **5.5% hit rate,
> ~29k tokens re-written on EVERY call, $0.12/call** — it drained the $5/day
> Sonnet cap in hours, which is how it was noticed (Stepan reported "Sonnet dies
> on the cap"). Proven on the real prompts, two different leads sharing one
> persona: old marking `read=0 / write=35,488` (MISS), new marking
> `read=35,488 / write=0` (HIT) — ~20x cheaper per call
> ($0.142 → $0.0071).
>
> Fix: mark EVERY leading system message again (bounded, one slot reserved for
> the history mark). That guarantees a breakpoint at the stable/variable
> boundary wherever it falls; anthropic matches the LONGEST cached prefix, so
> the extra marks cost nothing. Guarded by
> `test_apply_prompt_cache_marks_every_leading_system_message`.
>
> Lesson: verifying that a cache entry is WRITTEN is not verifying that it is
> later READ. The A/B that justified this change used one synthetic prompt with
> a single stable system message, so it never exercised the stable/variable
> split that real traffic has.
>
> Now `apply_prompt_cache` places at most **two** breakpoints: one at the END
> of the leading system run (caches the whole static prefix, however many
> messages it spans) and one ROLLING breakpoint at the END of the conversation
> (so next turn `[system + prior history]` is a cache read and only the new
> message is fresh). Measured live on Sonnet with a real 51k-char Stepan system
> prefix, each arm warmed independently — cache_read tokens on the next turn:
>
> | history | old (system-only) | new (system + history) | cost |
> |---|---|---|---|
> | 1k chars | 21205 | 21696 (+491) | **−14%** |
> | 10k chars | 21205 | 26016 (+4811) | **−58%** |
>
> The gain scales with history length — i.e. exactly the long multi-turn sales
> chat and backlog-reprocessing case. A small increment still caches (491
> tokens is under anthropic's ~2048 minimum) because it *extends* the already
> cached system prefix instead of standing alone. Same guards as before:
> non-str/empty content is never marked, no-op for non-anthropic providers.
>
> Measurement footgun worth remembering: the first three A/B attempts compared
> old-against-old, because the test imported `apply_prompt_cache` from the
> deployed container (still running the old code) — only inspecting litellm's
> transformed request body exposed it. When A/B-ing a not-yet-deployed change,
> define BOTH arms in the test script.
>
> **2026-07-24 (cache lifetime 5 min → 1 hour, `_CACHE_TTL`)**: anthropic's
> default `ephemeral` entry lives 5 minutes (timer refreshed on every hit);
> `"ttl": "1h"` widens that 12x. Justified by decomposing what we actually pay
> to WRITE, over 24h of live anthropic traffic:
>
> | write kind | calls | tokens | share |
> |---|---|---|---|
> | full-prefix rewrite (≥15k tok — the prefix went cold) | 38 | 949,559 | **90%** |
> | history increment (<15k tok) | 138 | 99,595 | 10% |
>
> So the dominant cost was never the per-turn increments — it was the shared
> system prefix expiring and being re-written **38x/day**. Break-even for the
> pricier extended write is a ~37% drop in written tokens; with 90% of the
> volume expiry-driven that clears comfortably. Secondary gain: a lead's
> follow-up turn lands inside 5 min only 73% of the time vs 89% within an hour,
> so the per-dialogue history breakpoint hits more often too.
>
> **Pricing correction is mandatory, not optional** (`_extended_ttl_write_premium`):
> `litellm.cost_per_token` has NO ttl parameter — verified on our version — so
> it prices every cache write at the 5-minute rate ($2.50/M) while anthropic
> bills a long-TTL write at `cache_creation_input_token_cost_above_1hr` ($4/M).
> Sending `ttl:"1h"` without this correction under-counts **every write by 37%**
> and silently blinds the daily caps — the same failure mode as the 2026-06-01
> and 2026-06-11 stale-pricing incidents. Rates are read from litellm's own map,
> never hardcoded, so they follow vendor price changes. Verified live: a 25,090
> token write recorded $0.1008 vs litellm's own $0.0632, i.e. the $0.0376
> premium (= 25,090 × ($4−$2.50)/M) is charged. Setting `_CACHE_TTL = None`
> reverts to the 5-minute default and disables the correction with it.
>
> **2026-07-24 (anthropic reasoning on `chat:sales` — and what actually blocked
> it)**: the ask was "pass thinking through to anthropic on chat:sales". Probing
> the live prod key showed the premise needed correcting on every point:
>
> - Sonnet-5 **already thinks by default** — a bare call returns a thinking
>   block, so there is nothing to switch on;
> - `thinking={"type":"enabled"}` is **rejected outright** by the API
>   (`"thinking.type.enabled" is not supported for this model`) — the working
>   knob is `reasoning_effort` (`high` keeps reasoning, `low` disables it);
> - and the real blocker was **our own code**: `_AnthropicAdapter` rewrites
>   `json_object` → `json_schema`, litellm routes that through Claude's forced
>   tool-use, and under forced tool-use Sonnet **stops thinking**.
>
> Measured, 3 runs each, on a JSON-instructed sales prompt:
>
> | request shape | thinking | valid JSON |
> |---|---|---|
> | `json_schema`, default effort (**the old behaviour**) | 0/3 | 3/3 |
> | `json_schema` + `reasoning_effort=high` | 1/3 | **2/3** |
> | no `response_format` | 2/3 | 3/3 |
> | **no `response_format` + `reasoning_effort=high`** | **3/3** | **3/3** |
>
> So reasoning and *forced* JSON are mutually exclusive on this model, and
> demanding both is the worst cell — it breaks the JSON as well. `chat:sales` is
> the lane where the reasoning IS the product, so it now keeps the caller's
> `json_object` untouched and asks for high effort; JSON correctness falls back
> to the broker's own JSON gate + bounded retry, the same net every other
> provider relies on. Every other lane keeps forced tool-use unchanged — the
> ~30% plain-text InvalidJSON that motivated the rewrite is still real there.
>
> Mechanically this needed the lane to reach the adapter: `ProviderAdapter.
> prepare(model, kwargs, capability=None)` and `call_llm(..., capability=...)`.
> One model (claude-sonnet-5) serves several lanes with opposite trade-offs, so
> the model name alone could never distinguish them. `capability` is optional,
> so health probes and any other adapter are unaffected.
>
> **2026-07-26 — REVERTED after ~2h in production.** The trade-off above did
> not survive real traffic: with chat:sales exempt from forced JSON, the lane
> returned **44% InvalidJSON** (19 of 43 billed calls unusable). Sampling the
> bodies showed Claude does not *almost* produce JSON there — it ignores the
> instruction entirely and answers in prose (3/3 plain Bahasa replies on the
> real 81k-char sales prompt). The earlier 3/3-valid measurement had used a
> short prompt that literally said "reply ONLY with a JSON object", which does
> not survive the real one — a reminder that a synthetic prompt can flip this
> class of result. Every lane forces JSON again; Sonnet's reasoning returns for
> free the day a caller stops sending `response_format` on this lane.
>
> The forced path has its own defect, now fixed broker-side: LiteLLM serves
> `json_schema` via a FORCED TOOL CALL, and Sonnet intermittently returns the
> tool *input* wrapped in `{"parameters": {…}}`, which LiteLLM forwards verbatim
> (it unwraps only a `"values"` wrapper, litellm#6741) — ~half of chat:sales
> replies arrived enveloped. `ProviderAdapter.normalize_json_text` (the
> post-response twin of `prepare`) unwraps ONE level, before the JSON gate,
> `record_usage` and the response cache, so callers and cached copies get the
> real object. Unwrap fires only on an unambiguous shape (single envelope key,
> object inner, not declared by the caller's own schema).
>
> For reference, **DeepSeek also reasons**, and the broker already drives it:
> `extra_body={"thinking": {...}}` on v4 models, disabled by default and forced
> ON for JSON prompts ≥16k chars (see `_DeepseekAdapter` — without it DeepSeek
> returns an empty body on large prompts).

> **2026-07-12 (PROVIDER-level affinity — considered, deliberately NOT
> built)**: after the same-day key-level cache-affinity note below, the next
> obvious step was pinning a whole (project → provider) pair. Rejected: the
> static free-first chain order already yields a stable first provider per
> capability, and key-level affinity captures the per-account prompt-cache win
> — re-ordering chains per project would trade free-tier economics for a
> marginal tail. Same date, monitor side (see architecture.md): adaptive probe
> cadence — alive keys probed hourly instead of every 600s sweep,
> dead/cooldown every sweep, micro-RPD (<200 req/day, e.g. sambanova's 20)
> alive keys never live-probed.

> **2026-07-12 (selector: TTL saturation cache + cache-affinity picks)**: two
> changes to `pick_and_reserve`, same motivation — the picker runs on the hot
> path of every provider attempt (~60-100k picks/day).
> **1. Saturation verdict cached 15s.** The pick SQL used to re-aggregate the
> ENTIRE current-day `usage_log` slice (per-key req/token sums over a 30-60k
> row day slice) on EVERY pick — O(day-rows × picks) work for a verdict that
> changes at day scale (a key crosses 95% of a *daily* quota once a day, not
> once a second). Now `_saturated_key_ids()` runs ONE query per
> `_SATURATION_TTL_S` (15s) computing the 4-axis ≥95% verdict for ALL keys
> (same cap resolution: manual > discovered > `PROVIDER_QUOTAS` seed); the
> pick SQL loses the `toks_today`/`defaults` CTEs entirely and just pushes the
> cached ids to the back of the ORDER BY — still a soft skip with the same
> all-saturated fallback. In-process per uvicorn worker;
> `invalidate_saturation_cache()` for tests/ops.
> **2. Cache-affinity key selection.** Provider prompt caches (deepseek's
> automatic prefix cache, gemini's implicit cache) are per ACCOUNT/key —
> pure `random()` rotation fragmented a project's stable prompt prefix across
> every key in the pool, so most calls re-paid for a prefix some other key had
> already cached (deepseek measured 56% hit rate; a warm single key can do much
> better). On success, `note_affinity_shared(project_id, provider, key_id)`
> (the in-process `_note_affinity` + the cross-worker store) pins the
> (project, provider) pair to that key for `_AFFINITY_TTL_S` (30 min ≈ the
> provider cache windows); the next pick (`project_id` kwarg, passed by
> `run_chat`/`run_embed`/`run_transcribe`) prefers the pinned key as a
> TIE-BREAK only — it never overrides the reserve lane, the saturation
> push-back, or any WHERE filter (cooldown/dead/capped), so a broken pinned
> key just falls back to random rotation. In-process map, per worker (2
> workers = worst case one extra cache warm each; no Redis dependency).
>
> **2026-07-20 (cache-STICKY fast path for paid per-account-cache providers).**
> The tie-break above concentrates SEQUENTIAL picks on the affinity key, but a
> CONCURRENT burst (Stepan sends replies in cron batches) hits `FOR UPDATE SKIP
> LOCKED`: only one call locks the pin key, the rest skip to other keys — each a
> cold cache — and re-pin to whatever they served, so the pin flips. Measured on
> deepseek chat:smart: a continuously-warm key caches 6-8k of the ~8.7k-token
> prompt (~75-90%), but cold-start calls dragged the aggregate to ~50%. For
> `_CACHE_STICKY_PROVIDERS` (deepseek, anthropic — PAID, per-account cache, no
> tight per-key RPM limit) `pick_and_reserve` takes a fast path BEFORE the
> SKIP-LOCKED query: `UPDATE … WHERE id = affinity_id AND <availability>` with
> no LRU/lock-skip, so every concurrent pick serializes on the one row and all
> get it — the cache stays hot. Falls through to the normal pick when the pin is
> unavailable (cooled / per-key cap spent) or hung (already nulled by the
> timed-out guard). Excluded for free/RPM-limited providers: concentrating them
> would hit rate limits and their cache gives no per-token discount (cerebras
> bills cache reads at full rate — it's just $0 because free). A warm deepseek
> input token is 50× cheaper ($0.0028 vs $0.14/M), so this is pure paid-spend
> reduction with no quality change.

> **2026-07-10 (anthropic JSON via tool-use)**: Claude ignores OpenAI's
> `response_format={"type":"json_object"}` (litellm drops the unsupported param),
> so it had no JSON enforcement and sometimes replied in PLAIN TEXT on follow-ups
> → InvalidJSON (~30% on chat:smart). A new `_AnthropicAdapter` upgrades a
> json_object request to a PERMISSIVE `json_schema`
> (`{"type":"object","additionalProperties":true}`), which litellm routes through
> Claude's native tool-use → guaranteed JSON object, with the caller's own fields
> preserved (verified 8/8 valid, all 17 fields). A caller-supplied real
> json_schema is left untouched.

> **2026-07-11 (cerebras schema quirk)**: cerebras 400'd `Invalid fields for
> schema with types ['array']: {'maxItems'}` on Stepan's chat:smart (~194
> BadRequests/45min) — it doesn't implement array-validation keywords in strict
> `json_schema`. Added `_CerebrasAdapter` (mirrors deepseek) downgrading
> json_schema→json_object; the JSON gate + caller validation cover grammar
> (cerebras is already out of `structured` for malformed JSON on schemas).
> Separately, a cerebras free-tier slowdown that day drove `TimeoutError`s (60s
> backstop) — left as-is on purpose: a slow-but-responding free provider should
> finish and spend free tokens rather than be cut off for a paid one; the
> timeout-→cooldown-→failover path already routes around a genuinely hung key.

> **2026-07-11 (gemini transcription fallback)**: transcription was
> `[groq, openai]` but there's no openai key, so it was groq-only. When groq's
> **free daily cap** parked all 4 whisper keys (~9h until the UTC reset), voice
> had zero capacity and the broker 503'd `no transcription key available`.
> Added **gemini** to the chain → `[groq, gemini, openai]`. gemini has no Whisper
> endpoint, so `transcribe()` branches: whisper providers use
> `litellm.atranscription`, chat providers (`_CHAT_TRANSCRIBE_PROVIDERS`) inline
> the audio as a base64 data-URI `file` part into `acompletion` with a
> verbatim-transcription prompt (`gemini-2.5-flash`, thinking off). Unlike
> Whisper (per-second, billed elsewhere) this bills per token, so
> `_transcribe_via_chat` prices it via `estimate_llm_cost` for paid keys. Granted
> `llm:audio` to all groq (1→4) and gemini keys. NB the audio *format* is
> verified accepted by gemini (a live probe reached 429, not a 400); the
> transcription *output* awaits a gemini key with capacity (paid id=16 top-up).
>
> **2026-10-03 (gemini transcription → dedicated ASR model)**: the gemini slot
> now uses Google's `gemini-3.5-transcribe` (`DEFAULT_MODEL["gemini"]
> ["transcription"]`) via `_transcribe_via_gemini_asr` — raw httpx POST to
> `generateContent` with `generationConfig.audioTranscriptionConfig`
> (`mode: VERBATIM`, no text prompt; without that config the model returns HTTP
> 200 with EMPTY output, so it cannot go through litellm/`_transcribe_via_chat`).
> Transcript = join of `candidates[0].content.parts[*].audioTranscription.text`
> (or `.text`); empty → raises so the chain moves on. Cost: `promptTokenCount`
> (~32 audio tokens/s) gives duration, priced at ~$0.005/audio-minute in
> `_WHISPER_USD_PER_MIN` (free-tier keys still zeroed by `_billed_cost`).
> Bake-off on 15 real Russian voice notes: groq turbo median 312 ms;
> gemini-3.5-transcribe 15/15 ok, median 1208 ms, 0 rate-limit errors;
> gemini-2.5-flash (chat) 13/15 (two 429), median 1264 ms; local faster-whisper
> 18.5 s. **Fallback:** `run_transcribe` walks one model per provider and never
> consults `MODEL_ROTATION`, so `transcribe()` itself retries
> `gemini/gemini-3.5-flash-lite` (chat transcription) on the same key when the
> ASR call fails for any non-auth reason (429 on the ASR model's own quota, 5xx,
> empty transcript). An auth-class error is re-raised immediately (the fallback
> would fail the same way). If both fail, the fallback's error is raised
> (`__cause__` = the ASR error) and the normal key cooldown applies.

> **2026-12-23 (local vision removed)**: the self-hosted Qwen3-VL-4B (provider
> `local`, compose service `vision-local`) is gone. It held 4.1-4.4 GB on an 8 GB
> host. On 2026-12-23 swap was 4095/4095 MB, about 1 token per second, and one
> picture took over 4 minutes; 9 of 22 attempts in 24 h failed and Gemini served
> the rest. The vision chain is now `gemini -> sambanova -> openrouter -> deepseek
> -> openai`. The regular walk tries the free keys of the whole chain in chain order:
> every free Gemini key, then sambanova free, then openrouter free. No paid key is
> called on the regular walk. A job that got no answer goes back to the queue, also when the
> chain has no live free key at all, with no paid call. Paid keys, in chain order (gemini,
> sambanova, openrouter, deepseek, openai), are used only on the job queue's final
> `paid_only` retry (`FREE_WALK_CAPABILITIES`, `free_first_walk`). Before 2026-12-23 a Gemini key was picked at random among free and
> paid. Budget caps and the refusal of unpriced paid calls are unchanged: a spent budget
> outside the final retry returns the job to the queue, and only the final retry ends as
> budget exhausted.
>
> Where pictures go: every picture goes to a cloud provider. Google (Gemini) is first,
> then SambaNova, then OpenRouter (which passes it to the host of the free Gemma model);
> on the final retry also DeepSeek or OpenAI if they have a key. Video and PDF go only
> to Gemini. `ProviderSpec.empty_is_failure`, the transport hook
> `call_timeout(capability)` and the pricing kind `local` are removed; every
> non-chat:deep call has the flat 60 s ceiling. See `docs/deploy-ops.md`,
> "Local vision removed (2026-12-23)".
>
> Superseded 2026-12-23: the local vision model described in this note was removed.
>
> **2026-09-12 (vision: slow but free)** — owner request: vera's image backlog
> (800 photos pending on her side, ~350 jobs/day) must drain on the local
> model, "долго, но бесплатно". Four changes, all measured on the day's
> traffic (vera vision, 24h: local 275 ok / gemini 46 / 22 jobs failed after 8
> retries; 349 jobs for 273 distinct payloads; local 45 TimeoutError + 173
> RuntimeError):
>
> - **Free walk** (`routing/chains.py:free_first_walk`,
>   `FREE_WALK_CAPABILITIES = {vision}`): the regular walk skips
>   `PAID_PROVIDERS`; deepseek/openai are reachable only on the job queue's
>   final paid_only retry. A busy local slot or a dry free pool now means
>   "retry later", never "pay now".
> - **One local slot per process** (`_local_vision_slot`, bounded by
>   `VISION_LOCAL_QUEUE_WAIT_S` = 240s): concurrent requests used to queue
>   INSIDE llama-server (`--parallel 1`) against the 300s HTTP timeout, so
>   the waiting one timed out, cooled the local key and spilled everything
>   behind it to the rate-limited cloud. Waiting for the semaphore is free
>   and outside the HTTP timeout; a wait past 240s is a RuntimeError (no
>   cooldown — local is healthy, merely busy) and the walk moves on.
>   `_call_timeout("vision","local")` grew by the same 240s.
> - **Undecodable inline images are refused at submit** (400,
>   `services/vision_payload.py:inline_image_problem`): an MP4 labelled
>   `image/jpeg` by vera's ingestor walked the whole chain 8 times in 24h.
>   vera treats a 400 as permanent and stops resubmitting.
> - **Vision joins the response cache (24h)**: identical resubmits (after
>   vera's 15-min poll deadline or her periodic re-queue) are answered from
>   memory instead of burning another 150s local run.
>
> What this does NOT change: local throughput (~100-160s per image at 3
> threads on a 4-core host shared with vera3/stepan2/sniffer — ~600 images a
> day at best). The backlog drains at that rate; vera's side (`media-worker`,
> deadline 900s, success marks, permanent-failure policy) was fixed by the
> owner the same day and matches this behaviour.

> **2026-09-12 (model refresh — DeepSeek V4.1, SambaNova gemma, gemini vision
> rotation, mistral out)**. A live inventory of every provider's `/models` on
> our own keys plus 7 days of `usage_log`, each move measured on the real
> litellm path before shipping:
>
> - **deepseek → `deepseek-flash`** (DeepSeek-V4.1-Flash, released 09-10) on
>   every lane, plus a NEW `vision` lane. `/models` on our keys lists only
>   `deepseek-flash` and `deepseek-v4-pro`; `deepseek-v4-flash` is a temporary
>   alias already served by V4.1 and **v4-pro is routed to V4.1-Flash from
>   2026-09-14 04:00 UTC**. Half the price (off-peak $0.15/$0.60 per M vs
>   $0.22/$0.66), 1M context, native vision. Verified live: text, json_object,
>   an inline base64 image (747 prompt tokens for a 200 KB JPEG) and
>   image+json_object. litellm has NO pricing entry for the new name, so
>   `litellm_adapter` registers the off-peak rates (peak_pricing doubles them
>   in the weekday windows — DeepSeek's own "off-peak = 50% of peak" rule).
>   Side effect: litellm's v4-flash entry carried the PEAK rate as base, so
>   v4-flash had been over-counted 2x around the clock.
> - **The v4-pro big-JSON escalation is GONE** (the `run_chat` model-rewrite
>   hook, 2026-07-21 → 09-12). Pro is retired, and on Stepan's REAL 112k-char
>   multi-turn sales JSON (job 481469, replayed N=5 across both thinking
>   modes) V4.1-Flash returns an all-whitespace body every time (finish=stop,
>   29-438 tokens) — **and so does v4-pro** (N=1). gemini-3.5-flash-lite served
>   the same job 5/5 valid in ~1.1s. Deepseek is the paid fallback on the money
>   lanes, not the fix; the thinking-keep heuristic in `_DeepseekAdapter` is
>   unchanged (no measurement favoured either mode) and now also matches the
>   `deepseek-flash` name (`_DEEPSEEK_HYBRID_PREFIXES`).
> - **Peak pricing is weekdays only.** DeepSeek's pricing page: "01:00-04:00
>   and 06:00-10:00 UTC, Monday through Friday (all other hours are off-peak)".
>   `DEEPSEEK_PEAK_WEEKDAYS` — Saturday/Sunday book flat.
> - **sambanova: chat:fast/prefilter Llama-3.3-70B → `gemma-4-31B-it`, and
>   vision added on it.** 7 days: sambanova 0 ok / 2087 errors — every Llama
>   call 429 "currently experiencing high demand", and gpt-oss-120b,
>   DeepSeek-V3.2 and MiniMax-M3 429 the same way. gemma-4-31B-it was the only
>   free model that answered: valid JSON under json_object AND strict
>   json_schema, and a correct description of a real image in 3.1s. 9 keys x
>   20 req/day back in play. chat:smart/sales/code stay on DeepSeek-V3.2 (owner
>   rule 2026-07-24: DeepSeek-family only on the money lanes).
> - **gemini: vision rotation + gemini-3.5-flash.** Vision had no rotation, so
>   every key's images hit 2.5-flash's single 20/day bucket (1351 ok / 2488
>   errors in 7 days) while sibling buckets sat idle. Measured on 3 real
>   images via the adapter path: 3.5-flash-lite 3/3 (1967ms), 3.5-flash 3/3
>   (2009ms), 3.1-flash-lite 3/3 (3143ms), 3.6-flash 2/3 with a 29s call
>   (excluded from vision — it would eat the 60s timeout), 2.5-flash 0/3
>   (bucket exhausted). 3.5-flash also 5/5 valid JSON on the 112k sales prompt
>   → added to the chat rotation. `MODEL_ROTATION["gemini"]["vision"]` is new.
> - **mistral chained nowhere.** All 7 free keys answer every call with 429
>   code 1300 and `x-ratelimit-limit-req-minute: 0` — the account's free
>   tier is switched off, not busy (0 ok / 2174 errors in 7 days). Removed
>   from chat:fast, chat:code, structured, prefilter, translate; the
>   `DEFAULT_MODEL` entry stays for a one-line re-add.
> - Not changed, for the record: zai `glm-4.6v-flash` (free vision) answered
>   1 of 4 probes, the rest 429 "overloaded" — not a chain candidate; cohere
>   trial keys are at their 1000 calls/month; the paid gemini key 16 429s
>   "prepayment credits are depleted" (owner top-up); groq/cerebras have no
>   newer free models on our keys (llama-4-scout is gone from groq's list).
>   Probes: `deepseek` → `deepseek-flash`, `sambanova` → `gemma-4-31B-it`.
> - **Follow-up the same hour — `_SambanovaAdapter`.** Driving the DEPLOYED
>   `call_llm` path with a real image showed litellm's native `sambanova/`
>   provider flattening the content list to a string: the image never reached
>   gemma and it answered "Пожалуйста, предоставьте изображение" with a 200
>   (tokens_in=90). The same model through litellm's OpenAI-compatible client
>   with `api_base=https://api.sambanova.ai/v1` described the receipt correctly
>   (tokens_in=288). Image requests are now rerouted that way in the adapter;
>   text/JSON stays native. No production vision job had reached sambanova yet.
> - **Same hour — `downgrade_json_schema`** (`providers/adapters.py`, shared
>   by the deepseek and cerebras adapters). The first deepseek-flash traffic
>   showed 30 BadRequests in one burst: `"Prompt must contain the word 'json'
>   in some form to use 'response_format' of type 'json_object'"`. The
>   json_schema → json_object downgrade had simply DROPPED the schema since
>   2026-07-07, so any caller relying on json_schema alone (vera's
>   `claude_session` summariser never says "json") 400'd on every deepseek
>   attempt — 40 more on 09-09 under the old model name. The downgrade now
>   inlines the schema as text at the end of the last user message (prompt
>   cache prefix untouched, caller's message objects never mutated). Replayed
>   on job 482277: 400 → valid JSON with every required key given a 12k
>   budget; the hint does not lengthen the reply (6835 vs 7056 tokens with a
>   bare "respond with a JSON object"). That caller's own max_tokens=4000 is
>   overrun by deepseek's ~7k-token summary either way — a caller budget
>   issue; gemini serves the same job within budget.

> Superseded 2026-12-23: local vision was removed; see the 2026-12-23 note above.
>
> **2026-08-31 (local vision leads)**: `vision` became
> `[local, gemini, openrouter, openai]`. Self-hosted Qwen3-VL-4B on this host
> (compose service `vision-local`, upstream `llama-server`) now heads the chain.
> Rationale: over 14 days vision succeeded on 8% of calls — 1762 ok against
> ~20000 CapBlock/RateLimit errors — so the cloud providers were precisely the
> ones not answering, while one client kept submitting 240-300 distinct images
> a day.
>
> Transcription has no self-hosted tier (retired 2026-10-04); here there is no
> free-and-fast cloud alternative: local is ~69s/image and unmetered, the cloud tier
> is rate-limited. The cloud tail stays for two jobs — the 00:00 UTC peak hour
> (162 images arrive in an hour, ~3x what one serialized worker clears) and
> images passed by remote URL, which the local provider does not fetch.
>
> `local` needs its OWN `api_keys` row (`provider='local'`,
> `label='vision-local'`, scope `llm:vision`) — NOT the `llm:vision` scope added
> to a key of another capability. `cooldown_until`/`is_alive` are per-row, so
> sharing one would let a vision-side failure cool that capability.

> **2026-07-11 (vision free fallback)**: the `vision` chain was `[gemini,
> openai]`. Under load every gemini key cooled down at once (vision shares the
> gemini pool with chat) and there's no openai vision key, so vision jobs
> starved — `run_chat` returned no provider, `deep_jobs` retried to `_MAX_RETRIES`
> and gave up ("no provider available for vision"), leaving Stepan's image jobs
> pending until timeout. Fix: insert **cloudflare** (free `@cf/llava-hf/llava-1.5-7b`,
> a separate key pool that isn't rate-limited by chat traffic) between gemini and
> openai → `[gemini, cloudflare, openai]`. anthropic stays OUT (it 400'd on image
> URLs, 2026-07-01). Also granted project stepan2 the `llm:audio` scope so voice
> transcription stops 403-ing (the scope existed in CAPABILITY_SCOPE but wasn't
> in dashboard `_KNOWN_SCOPES`; see [auth.md](auth.md)). **Root cause found after
> the chain fix:** cloudflare then WAS tried but every call raised "Missing
> CLOUDFLARE_ACCOUNT_ID" — `pick_and_reserve`'s `ApiKeyRow` hydration (from
> `RETURNING *`) had silently dropped the `account_id` column, so
> `_CloudflareAdapter.key_extra` never built the account-scoped `api_base`.
> cloudflare had 295 errors / 0 successes across every chain it sat in. Fixed by
> hydrating `account_id`; a Postgres selector test now asserts it survives
> selection. **BUT** once cloudflare could actually reach Workers AI, its llava
> returned empty completions (0 tokens) on vision — "done" but useless. So
> cloudflare is pulled from vision and the free fallback is **openrouter**
> (`google/gemma-4-31b-it:free` — an instruct multimodal model, NOT reasoning;
> verified live returning a real caption, cost 0) → final chain `[gemini,
> openrouter, openai]`. First tried `meta-llama/llama-3.2-11b-vision-instruct:free`
> but that 404s (delisted) — picked gemma-4 from openrouter's live free-vision
> list. Granted `llm:vision` to ALL 7 openrouter keys: their free-tier limits are
> per-account (independent), so vision gets a wide second pool (8 gemini + 7
> openrouter) that a chat spike on any single key can't fully drain. (cloudflare
> stays wired for chat where the account_id fix makes it usable; anthropic stays
> out of vision — 400s on image URLs.)

> **2026-07-11 (stale error state + humanized error display)**: a rate-limited
> key that recovered kept showing status `жив` (alive) alongside a phantom
> `last_error` until the next monitor probe cleared it (up to `MONITOR_INTERVAL_S`
> = 10 min). Root cause: `mark_cooldown` writes `last_error`/`cooldown_until`, but
> the success path (`selector.record_usage`) never cleared them — only
> `monitor.py`'s probe did. Fix: a genuinely successful call (`status == "ok"` and
> no `error_kind`) now resets `last_error = NULL, error_count = 0, cooldown_until
> = NULL` inline, mirroring the monitor's confirmed-alive reset. Also, the
> dashboard's `_friendly_reason` now collapses raw throttle dumps (a tidy
> `rate limit`, `litellm.RateLimitError: geminiException - {..json..}`, `429`,
> `RESOURCE_EXHAUSTED`) to one clean bilingual label (`rate limited` / `лимит
> запросов`); `monthly quota` stays its own label so Mistral's monthly ceiling
> doesn't read as a transient throttle. NB: error handling is per-**provider**
> (`providers/adapters.py` request quirks + `classify_provider_error`'s
> per-provider sign lists), NOT per-key — every key of a provider shares them.

> **2026-07-10 (cooldown — stop exhausted keys churning + reach reserve keys)**:
> `cooldown_until` honoured a provider's `retryDelay` literally. A free Gemini key
> whose DAILY quota is used up still returns a short `retryDelay` (~24s), so the
> broker re-picked the dead key ~100×/hr — burning the per-provider attempt
> budget, inflating the error count, and starving reserve (`is_reserve`) keys:
> because the shared pool never stayed exhausted, `pick_and_reserve` never fell
> through to the reserve key (it sorts last). Fix: floor a retry hint at the
> escalating adaptive backoff — `max(retry_after, adaptive_cooldown)`. A one-off
> blip still waits ~the hint; a key that keeps 429-ing gets parked up to
> `MAX_COOLDOWN_S` (30 min) and drops out of rotation, so working keys (incl.
> reserve) are selected and the request stops wasting attempts. `is_reserve` is a
> per-key flag, NOT tied to paid tier — a reserve key IS used, just after the
> shared pool is genuinely exhausted. (Also made `adaptive_cooldown`'s window
> query portable so the SQLite gate exercises the retry-after path.)

> **2026-07-10 (token-cost optimization)**: DEFAULT_MODEL + chain changes after a
> live usage review of Stepan (project 4, hitting its $4/day cap with a ~40%
> error rate). Also: cerebras `gemma-4-31b` (new free non-reasoning model) wired
> for `translate`/`prefilter` + added to the translate chain (fast, unlike
> cerebras gpt-oss's ~16s think); `zai-glm-4.7` skipped (reasoning, no gain).
> **anthropic REMOVED** from chat:fast/smart/code/edit/structured — its one key is
> out of credit ("credit balance is too low") so it only flapped errors;
> DEFAULT_MODEL entries kept, re-add to the chains once the balance is topped up.
> **cloudflare added to chat:smart + chat:code** — same free @cf/openai/gpt-oss-120b
> it already serves on chat:fast (quality-neutral, same model family as
> cerebras/groq smart), extra free burst before the paid tail.
> **github REMOVED entirely** (provider + key + chains/DEFAULT_MODEL/quotas/probe) —
> free tier is ~150 req/day on 1 key with a non-UTC reset window, so the key sat
> exhausted (155 attempts / 0 success / all 429 on its last full day). Dead weight.
> **SUPERSEDED 2026-10-04 — see "Content failures: EmptyBody / InvalidJSON" at the
> end of this file: there is no same-provider key retry any more.**
> **Empty-body retry (JSON gate)**: a blank/whitespace response is now a TRANSIENT
> throttle, not a model defect — DeepSeek's json_object intermittently returns an
> empty string on very large prompts (~24% on Stepan's 52k-char follow-up prompt,
> random per key/call). run_chat retries the SAME provider's next key (usually
> valid) instead of skipping the provider; recorded as `EmptyBody` (vs the
> `InvalidJSON` used for non-empty malformed bodies, which still skip the model).
> CAPPED at `_MAX_EMPTY_RETRIES=3` (raised from 1 on 2026-07-31). The old cap of
> 1 assumed a big-prompt empty was DETERMINISTIC — "empty on every key/call".
> Six hours of live `chat:sales` on `deepseek-v4-pro` disproved that: 185 ok vs
> 179 `EmptyBody` at avg_in 31247/31299 and cache_read 30722/30916 — same model,
> same key, same prompt size, same cache behaviour, only the outcome differs.
> It's a ~49% coin flip, so the retry count is the lever: 2 attempts leave 24%
> unanswered, 4 leave 6%. Retries are cheap because `pick_and_reserve` does not
> exclude keys already tried, and DeepSeek's prompt cache is per-key — a retry
> re-reads the warm 31k-token prefix at ~1/120th of miss price (98.2% cache-read
> measured on key 110). The cost is ~15s of added latency per extra attempt,
> well inside the 60s call timeout and the 18-min walk deadline. Still capped
> (`_max_keys("deepseek")` is 5) so a genuine provider outage fails over instead
> of spending every key. After the cap it's a normal miss → next provider. Root
> trigger is still the caller's oversized system prompt, not the broker.
> **Unpriced paid models are refused (2026-12-13).** A paid-key call on a model with no
> known price raises `UnpricedModelError` before the provider request
> (`REFUSE_UNPRICED_PAID_CALLS`, default on). Chat, embedding and transcription walks
> then try only the free keys of the same provider, like a cap block; a chat walk whose
> only failures are such refusals returns `RequestRejected` at once. See
> [pricing.md](pricing.md).
> **A cap-blocked paid key no longer disqualifies its provider's free keys
> (2026-08-26).** On `CostGuardError` the walk downgrades to `require_tier=
> "free"` and now RETRIES THE SAME PROVIDER before moving on, instead of
> breaking straight to the next one. The old break was correct while every
> provider was all-paid or all-free. gemini is MIXED — one paid key plus
> seven free — and the moment that paid key gained `llm:chat`, one CapBlock
> on it wrote off the whole provider: measured on stepan2 with its project
> cap spent, 25 consecutive attempts were CapBlock and the free gemini keys
> were never tried. The retry is bounded by the same `_max_keys` loop, and
> `pick_and_reserve` is now filtered to free, so no second CapBlock can be
> booked for that provider.
> **Free gemini now leads both money lanes (2026-08-26).** `chat:smart` is
> `gemini, deepseek, sambanova, anthropic`; `chat:sales` keeps Sonnet in front
> but is now `anthropic, gemini, deepseek, sambanova`. This reverses the
> 2026-07-17 "deepseek leads, quality beats price" decision, on a replay of
> Stepan's REAL pending sales job (135k chars, his own max_tokens=2000, N=8,
> JSON mode):
>
> | model | ok | invalid | truncated | out avg | median | p90 |
> |---|---|---|---|---|---|---|
> | deepseek-v4-flash | 6/8 | 2 | **2 (length)** | 2035 | 18413ms | 26054ms |
> | gemini-3.1-flash-lite | 8/8 | 0 | 0 | 113 | 1405ms | 1579ms |
> | gemini-3.5-flash-lite | 8/8 | 0 | 0 | 84 | 1366ms | 1661ms |
> | gemini-3.6-flash | 8/8 | 0 | 0 | 81 | 9676ms | 14632ms |
>
> The paid anchor was the weak link: deepseek averages 2035 output tokens
> against a 2000 ceiling, so its thinking pass eats the budget and one reply
> in four stops mid-JSON. More headroom is not the fix — 4000 measured worse
> on 2026-07-21. Free is not a downgrade on this workload.
>
> Consequence to know: `chat:smart` is no longer paid-led, so
> `_PAID_TAIL_CAPS` drops it and the "no usable paid key" alert stops firing
> for that lane (asserted in tests/test_monitor.py). `chat:sales` keeps it.
> **Model rotation inside a provider (2026-08-26).** `run_chat` no longer
> sends every key of a provider at the SAME model. Google meters its free
> tier as `GenerateRequestsPerDayPerProjectPerModel-FreeTier`, and on our
> projects that is **20 requests per day, per model, per key** — read
> straight off a 429 body (Google publishes 250; the live cap varies by
> region and account age). Because the counter is per MODEL, an exhausted
> `gemini-2.5-flash` says nothing about the rest: measured on one key the
> same day, 2.5-flash was exhausted while EIGHT other flash-class models
> still answered. One model per capability therefore stranded ~78% of our
> free Gemini capacity (8 keys x 20/day x 2 models = 320 calls/day used, of
> ~1440 available).
>
> `MODEL_ROTATION` (providers/litellm_adapter.py) lists the extra models.
> `models_for()` is the plain read of it — primary from DEFAULT_MODEL first,
> then the extras — and is what a caller wants when it has no primary of its
> own. `rotation_for()` returns the extras ALONE;
> `rotation_for()` returns them WITHOUT touching DEFAULT_MODEL, so
> llm_service can keep resolving the primary through `model_for` (which the
> tests monkeypatch) and bolt the rotation on top. The index is
> `(rotation_base + attempt_in_provider) % len(pool)`, where `rotation_base`
> is fixed once per provider from the first key actually picked: the key id
> varies the model that burns its quota first (LRU order differs per
> request), while advancing by attempt alone guarantees consecutive attempts
> hit DIFFERENT models. Folding both into one modulo does NOT — key 21 at
> attempt 0 and key 25 at attempt 2 both land on index 0 of a 3-model pool.
>
> Only models measured N=5 on a real sales-shaped JSON prompt and scoring
> 5/5 valid JSON are listed. `-latest` aliases are banned outright (guarded
> by a test): `gemini-flash-lite-latest` failed 5/5 with a 400 because it
> resolves to a 3.7-class model that rejects `reasoning_effort="disable"`,
> and the alias also slips past the version-prefix check in `_GeminiAdapter`.
>
> Caveat that still stands: our 429 cooldown is per KEY, so a quota 429 on
> one model still parks the whole key. Rotation helps because the NEXT
> attempt uses a different key AND a different model; it does not make an
> already-cooling key's other buckets reachable.
> - **deepseek moved to `deepseek-v4-flash`** (chat:fast/smart/edit/code,
>   2026-07-17) ahead of `deepseek-chat`'s deprecation (2026-07-24 15:59 UTC).
>   The 07-10 revert-story is now understood: v4 defaults to THINKING mode and
>   its hidden reasoning_content ate the max_tokens budget (truncated JSON,
>   ~49% InvalidJSON on chat:fast); `reasoning_effort=disable` was the wrong
>   knob. The right one is the body param `thinking={"type":"disabled"}` —
>   `_DeepseekAdapter` sets it (confirmed live: valid JSON at mt=120 on a
>   17k-token system prompt, reasoning empty). DeepSeek's own mapping:
>   "deepseek-chat corresponds to the non-thinking mode of deepseek-v4-flash".
>   Cheaper ($0.14/M in, cache-hit $0.0028 vs chat's $0.28/M).
>   **Hybrid knob (same day):** because non-thinking v4 IS deepseek-chat, it
>   inherits chat's deterministic EMPTY `json_object` body on ~30k-char
>   prompts (resurfaced within minutes: 8 EmptyBody on Stepan followups,
>   input billed for nothing). Thinking mode worked there at ~10k-tok prompts
>   (482 prod calls, zero EmptyBody). So the flash adapter disables thinking
>   EXCEPT when json + prompt ≥ 24k chars + max_tokens ≥ 1000.
>   **v4-pro for big JSON (2026-07-21):** as Stepan's system prompt grew to
>   ~50k chars the thinking net stopped holding — v4-flash + json_object now
>   empties even WITH thinking (verified live 4/4 empty on a real 51k-char
>   reply prompt, both thinking modes). `run_chat` now upgrades big JSON
>   deepseek calls (json + prompt ≥ 24k chars) to v4-pro via a model-rewrite
>   hook in `run_chat` (REMOVED 2026-09-12, see below); flash stays for everything else (3× cheaper,
>   works below the threshold). Chosen in `run_chat` (not the adapter) so
>   `use_model` carries the pro model into cost estimation/booking — an
>   adapter-side model swap would bill pro as flash. Pro still hits the
>   per-key prompt cache (cache-read $0.00363/M ≈ 1/120th of miss), so the
>   static-catalog prefix stays cheap even at pro rates.
>   **Correction, hours later (same day):** first shipped with pro forced to
>   ALWAYS run no-thinking — based on a single N=3 test on one flat
>   system+user prompt that happened to show 0/3 empty without thinking. Real
>   prod traffic on a genuine multi-turn (19-message) reply prompt (job
>   75792) told the opposite story at N=6: pro no-thinking emptied **6/6**
>   (100% — WORSE than pre-upgrade flash, an active regression), pro **with**
>   thinking emptied only 2/6, flash either way emptied 5/6. So pro gets NO
>   special-cased no-thinking override — it shares the exact same
>   thinking-keep condition as flash (json + prompt ≥ 24k chars + max_tokens ≥
>   1000). On multi-turn dialogs the reasoning pass is apparently what makes
>   DeepSeek actually emit the body at all, for either v4 variant; forcing it
>   off just reproduces the empty-body bug on pro too. Even with thinking
>   kept, ~33% empty is NOT zero (measured again 2026-07-31: ~49% on live
>   chat:sales) — `_MAX_EMPTY_RETRIES=3` gives three same-provider retries
>   (~6% chance all four attempts empty), and if ALL empty the
>   walk falls to the free tail same as before this whole change existed; this
>   upgrade narrows the failure window, it doesn't eliminate DeepSeek's
>   empty-body bug outright. Lesson: a single small-N test on one prompt SHAPE
>   doesn't generalize across prompt shapes (flat vs multi-turn) — this one
>   needed real production traffic to catch.
>   **max_tokens headroom (same day, hours later still):** with thinking kept,
>   real prod calls still showed EmptyBody/InvalidJSON at Stepan's
>   max_tokens=2000 — reasoning_content shares the SAME token budget as the
>   visible JSON body, and usage_log showed the bad calls averaging 1662-1936
>   output tokens (right up against the 2000 cap) vs 1202 for clean successes:
>   reasoning was eating nearly the whole budget, starving the JSON. Live A/B
>   on the same real prompt (N=6, thinking on): mt=2000 → 1/6 bad, ~28s avg,
>   38s max; **mt=3000 → 0/6 bad, ~18s avg, 24s max** (headroom removes the
>   truncation AND is faster — no retry-inducing dead end); mt=4000 → 1/6 bad
>   again, higher latency (not monotonic, no reason to push further). The
>   adapter now raises `max_tokens` to 3000 on the thinking-keep path
>   (`_DEEPSEEK_THINKING_HEADROOM_TOKENS`) — only ever UP, never overriding a
>   caller who already asks for more. Comfortably under the 60s call timeout
>   and the 90s chat:smart client budget either way, so no timeout knob
>   needed. Three fixes in one day for the same root cause (thinking-keep →
>   thinking-uniform-across-v4 → max_tokens headroom) — each one caught by
>   real prod traffic, not the prior test.
>   **Savings-side chain reorder (same day, hours later still):** even
>   working correctly, deepseek-v4-pro was 92.6% of stepan2's ENTIRE daily
>   spend, and 63.8% of that day's deepseek cost landed in DeepSeek's own
>   peak-pricing hours (`providers/peak_pricing.py`: UTC 01-04/06-10 — WIB
>   08-11/13-17, unfortunately Jakarta's real lead-inquiry hours) despite
>   FEWER calls there than off-peak. Free JSON-capable providers (gemini,
>   sambanova's DeepSeek-V3.2) already serve the same big prompts for $0 in
>   testing. `deprioritize_deepseek_for_savings` (`routing/chains.py`) sinks
>   deepseek behind any free provider that follows it in the chain, when
>   `should_defer` is True — `run_chat` sets that flag when EITHER
>   `peak_multiplier("deepseek", at) > 1.0` OR
>   `is_deepseek_big_json_prompt(response_format, messages)` (the same
>   threshold the (since-removed) pro escalation used, factored
>   out so both decisions share one source of truth). Free gets first shot;
>   deepseek still anchors the chain right before the paid tail, escalated to
>   only when free genuinely fails — no reliability cost, pure savings. A
>   no-op everywhere else: `chat:code`/`chat:edit` already position deepseek
>   after their free tier (checked structurally — "does any free provider
>   follow deepseek in this chain" — not a capability-name check), so only
>   `chat:smart`'s cache-warm-anchor position is ever touched.
>   `run_chat` gained an `at: datetime | None = None` param purely so tests
>   can pin the clock — without it, this reorder is real-wall-clock-dependent
>   and flips any test asserting deepseek-first order depending on when CI
>   happens to run (caught 2 existing tests failing this way during
>   development, mid-review, simply because it was a real peak hour at the
>   time).
>   **Third trigger — empty-body storm (2026-07-22 evening):** after the fixes
>   above, deepseek ran at **0% empty from 11:00-19:00 UTC**, then jumped to
>   **34-46% empty on BOTH v4 models from 20:00 on**, for hours. Not our code
>   (unchanged since 07:39) and not an outage — a trivial short JSON prompt
>   still answered 3/3 on both models at the same moment, while production's
>   6.5-8.8k-token prompts emptied: DeepSeek's long-context generation buckling
>   under evening load. Every empty body is BILLED (input charged, no answer),
>   and free providers were serving the same traffic fine throughout
>   (sambanova: 111 successes at $0 during the storm). So `circuit` gained
>   `note_empty_body` / `providers_in_empty_storm` (mirroring the timeout
>   breaker, but with a longer `_EMPTY_MEMORY_S` = 600s window since a provider
>   degradation outlasts a single call), fed from `_record_json_miss`, and
>   `run_chat` adds it as a third `should_defer` trigger at
>   `_EMPTY_STORM_MIN_KEYS` = 2 distinct keys (one flaky key must not reorder
>   the chain). Deliberately a DEFERRAL, not the selector's hard skip that a
>   timeout storm gets: an empty-storming provider still answers 54-66% of
>   calls, and hard-skipping would push that traffic to the paid tail —
>   anthropic measured ~7x deepseek per successful reply ($0.0445 vs $0.0065),
>   i.e. the "safety" reroute would cost more than the waste it avoids.
>   **Threshold lowered 24k → 16k chars (2026-07-23).** The empties kept
>   coming, and the breaker above could not fire on them: cache-sticky pick
>   pins ALL of a project's deepseek traffic to ONE key, so a storm shows up as
>   one key emptying repeatedly, never the 2 distinct keys the breaker needs.
>   The actual cause was the threshold itself. 24k had been chosen as a "safe
>   margin" under a 30k failure probe, but the 16k-30k band was never measured
>   and flash empties far below 24k — production: flash SUCCEEDS at avg 3397
>   prompt tokens (~11k chars) and EMPTIES at 6526-7183 (~22-24k chars). A
>   measured batch of 30 live Stepan prompts: median 23515 chars, **11/30 in
>   the 16k-24k band** — ~37% of traffic sitting just under the threshold,
>   staying on flash, emptying. `_DEEPSEEK_JSON_EMPTY_CHARS` now sits at 16k,
>   the highest size flash is actually VERIFIED to handle (4/4 OK), i.e. at
>   evidence rather than at a guessed margin.
>   Explicitly a STOP-GAP trading cost for reliability — that ~37% now
>   escalates to v4-pro (3x per-token) or gets served free by the savings
>   reorder. The real fix is caller-side: Stepan's system prompt alone is
>   **94% of the payload** (median 22122 of 23515 chars), and trimming it under
>   ~15k chars puts this traffic back on cheap flash entirely. Raise the
>   constant back toward 24k only with fresh measurements — it has already been
>   wrong in that direction once.
> - **gemini `chat:smart` `2.5-pro` → `2.5-flash`**: 2.5-pro's free tier
>   (~50-100 RPD/5 RPM) 429'd ~100% under smart volume (4096 err / 0 ok in 3d);
>   2.5-flash (~250 RPD/10 RPM ≈ 2000/day across our keys) serves it for free.
> - **gemini `prefilter`/`translate` → `2.5-flash-lite` (2026-07-18)**: Google's
>   free quota is PER MODEL per key, so flash-lite's 1000 RPD/key bucket (4×
>   flash's 250) sat unused while flash burned its scarce quota on utility
>   calls. Live A/B on our keys: translate byte-identical, prefilter JSON
>   identical (faster), sales-JSON on par. vision/smart/structured stay on
>   flash — the freed quota is theirs. Caveat: the 429 cooldown is per KEY, so
>   once flash's quota 429s a key into cooldown its flash-lite bucket is
>   unreachable too — the extra quota helps exactly while the key is not
>   cooling.
> - **cohere `chat:smart`/`chat:code` `command-a-03-2025` → `command-r7b-12-2024`**:
>   flagship command-a billed ~$2.4/day mostly on FAILED calls; r7b is the cheap
>   fallback tier.
>
> **2026-06-26**: Cohere retired `command-r` / `command-r-plus` on 2025-09-15.
> Cohere chain now routes through `command-r7b-12-2024` (small/fast) for
> `chat:fast` / `prefilter` / `structured` / `chat:smart` / `chat:code`.
> Embed model `embed-english-v3.0` unchanged.
>
> **2026-07-01**: `chat:edit` narrowed to JSON-reliable providers only —
> `[gemini, deepseek, anthropic]`. mistral / cohere were dropped (and their
> `chat:edit` DEFAULT_MODEL entries removed): when gemini was on cooldown they
> returned Bahasa-drifted and torn JSON that broke Coach. The `llm:edit` scope
> on existing mistral/cohere keys is now inert — harmless, no cleanup needed.
> Supersedes the 2026-06-26 free-breadth extension.
>
> **2026-07-01**: cerebras quota is TOKENS-only (1M/day). The `req/day` axis
> was dropped from `PROVIDER_QUOTAS` and auto-discover no longer ingests
> cerebras' `x-ratelimit-limit-requests-day` header — a single key logged
> 4,866 req against its 2,400 header without a 429, so it was never a hard cap.
>
> **2026-07-01**: cost tracking restored (`cost_per_token`; `completion_cost`
> had silently zeroed all costs since 2026-06-27) and DeepSeek peak/valley
> pricing added (2x in peak UTC hours from mid-July). See **Cost guard**.
>
> **2026-07-02**: mistral quota has no daily axes. Confirmed live: mistral
> publishes only PER-MINUTE headers (`x-ratelimit-limit-req-minute=50`,
> `-tokens-minute=50000`) — no daily cap. The old `req_per_day=86_400` /
> `tok_per_day=500_000` seed was invented, never backed by evidence; real keys
> sustained 1.3-1.7M tok/day at ~260% of the fake cap while 99.96% `ok`,
> showing fully red on the dashboard despite being alive and healthy.

> **2026-10-02 chain prunes (usage_log, 7d).** cohere removed from `chat:fast`,
> `structured`, `prefilter`, `translate` (command-r7b: 1 ok / 66 err on fast,
> 9 / 1136 on structured; trial keys at the 1000 calls/month cap + InvalidJSON);
> kept in `embedding`. openrouter removed from `structured` and `chat:fast`
> (gemma-4-31b:free: 0 ok / 101 and 0 / 1744, all 429 - free models are capped
> at 50 req/day per account). cerebras removed from `prefilter` and `translate`
> because Cerebras deleted gemma-4-31b on 2026-09-03.

## Capability → provider chain + required scope

Source of truth: `src/aibroker/routing/chains.py` (`CAPABILITY_CHAINS`,
`CAPABILITY_SCOPE`). Routes and the selector import from here — never duplicate
these tables. A drift test asserts every capability has a scope and every
provider in a chain has a `DEFAULT_MODEL` entry.

| Capability | Chain (left→right) | Scope | Notes |
|---|---|---|---|
| `chat:fast` | cerebras → groq → gemini → sambanova → zai → cloudflare | `llm:chat` | **FREE-ONLY (2026-07-21, owner): no paid tail.** deepseek/anthropic/openai removed so the scarce deepseek budget is reserved for the chat:smart money lane. On fast the paid tail was ONLY ever deepseek (anthropic/openai never reached, 0 calls/7d); removing just deepseek would have shifted ~2969 calls/wk to anthropic-haiku (~6× pricier), so the whole tail is gone. fast = triage/simple followups → a saturated free pool retries (`has_paid_tail("chat:fast")` is now False, so no final-retry paid_only escalation). cloudflare = gpt-oss-120b. nvidia removed (kimi-k2.6 → 404). |
| `chat:smart` | **gemini** → deepseek → sambanova → anthropic | `llm:chat` | **Current order (since 2026-08-26): gemini leads, deepseek is the paid fallback behind it.** Measured on Stepan's real 135k-char sales prompt (N=8): gemini-3.1-flash-lite 8/8 valid JSON, median 1.4 s, free; deepseek-v4-flash 6/8, median 18 s, 2 of 8 cut off at `finish_reason=length`. openai was removed 2026-07-24. **History — 2026-07-17 (owner-approved, cap $0.50→$1):** deepseek had been moved to the head as the one exception to free-first — Stepan's money lane led with ONE strong model (deepseek-flash since 2026-09-12 — V4.1; was v4-flash — hybrid thinking) for stable quality + warm per-account prompt cache (hit input $0.0028/M ≈ $0.0004/reply). The rest of this cell is the dated history of the 2026-07-21/24 prunes. **2026-07-21 quality prunes (owner request "keep only providers that give good answers"):** removed **mistral** (0 smart calls/7d, AuthError keys), **cohere** r7b (86% InvalidJSON), **openrouter** gemma-31b (0 ok ever), and — later — **gpt-oss-120b (cerebras/groq/cloudflare)** entirely: owner found its sales replies weak ("тупит") and those providers have nothing smarter (checked). On 2026-07-21 smart ran only genuinely-smart models: deepseek → gemini-2.5-flash (free) → sambanova **DeepSeek-V3.2** (FREE deepseek-quality) → paid anthropic/openai (since reordered and openai dropped, see above). Accepted tradeoff: no free gpt-oss safety net → once deepseek's $1 cap + gemini/sambanova free quota are spent, smart hits the paid tail (higher cost) not a weak-but-free reply. gpt-oss stays PRIMARY on chat:fast.  **2026-07-24 (owner): rotate ONLY gemini, anthropic and DeepSeek-family models — `openai` (gpt-5) removed.** It was the last-resort tail and never earned its place: by the time the walk got past deepseek + free gemini/sambanova + anthropic, retrying is the honest outcome rather than reaching for the priciest model in the pool. **sambanova stays** because it qualifies on the MODEL, not the vendor — its chat:smart model IS `sambanova/DeepSeek-V3.2` on a free tier (deepseek quality at $0; it carried the lane through DeepSeek's own 2026-07-22 empty-body degradation, 111 successes at $0). Guarded by `test_chat_smart_rotates_only_gemini_anthropic_and_deepseek_models`, which checks the resolved model per provider, so re-pointing sambanova at a non-DeepSeek model fails the build instead of silently widening the lane. Paid tail is now deepseek + anthropic — `has_paid_tail` stays True and the monitor's paid-tail alert keeps working. |
| `chat:sales` | **anthropic → gemini** → deepseek → sambanova | `llm:chat` | **Second exception to free-first (2026-07-23, owner-approved):** Stepan2's "smart LLM sales, no rigid script" lane. **anthropic claude-sonnet-5 LEADS** — the strongest model for open-ended persuasive replies — billed on its own **$5/day** key. gemini is SECOND (2026-08-26: free AND measurably better than deepseek on Stepan's real prompt — see `chains.py`); deepseek-v4-flash is the paid fallback after it; sambanova is the free tail. **openai deliberately not wired** (reserve the paid budget for Sonnet only). anthropic keeps its lead through both `deprioritize_for_json` (Sonnet is JSON-reliable, never sunk) and `deprioritize_deepseek_for_savings` (rewritten to move ONLY deepseek + the free tail that trails it — a provider AHEAD of deepseek is never touched). Prompt caching pays here: `apply_prompt_cache` marks the large stable system prefix and `_CACHE_STICKY_PROVIDERS` already pins anthropic per-project so the cache stays warm across replies. Reuses `llm:chat` scope (no key/project re-scoping); client opts in per-request via `?capability=chat:sales`. |
| `chat:code` | cerebras → groq → openrouter → gemini → sambanova → cloudflare → anthropic → deepseek → openai | `llm:chat` | Strict free-first. mistral removed 2026-09-12 (its free tier answers every call with a zero rate limit); github removed 2026-07-10; anthropic RE-ADDED the same day (balance topped up) — the earlier "anthropic removed" here was stale. |
| `chat:edit` | **gemini → deepseek → anthropic** | `llm:edit` | Coach editor (Stepan). JSON-reliable only: gemini (free, thinking disabled) → deepseek-flash (V4.1 since 2026-09-12; thinking disabled) → anthropic (re-added 2026-07-10 after the top-up; `docs/providers.md` had it right, this row did not). mistral/cohere/cerebras/groq/openrouter excluded — malformed JSON breaks Coach. |
| `chat:deep` | **nvidia** (nemotron-3-ultra-550b-a55b) | `llm:deep` | Long-context/reasoning lane, 1M-token context. No latency guarantee — single-provider, no fallback. **Async-only** — `POST /v1/chat` returns **410 Gone** (all capabilities); use `POST /v1/jobs?capability=chat:deep` (or `/v1/deep`) + `GET /v1/jobs/{id}`. |
| `chat:batch` | **gemini** (`gemini-3.5-flash-lite`), subscription first (Codex or Claude, `CHAT_BATCH_SUBSCRIPTION_MODELS` or the project's `SUBSCRIPTION_PRIMARY` list) | `llm:chat` | **New 2026-12-18 (owner: mass text analytics, SIM).** Text only, no tools, priority batch, `POST /v1/jobs?capability=chat:batch`. Free-tier gemini keys first, then the paid gemini key under the `$` cap (`FREE_THEN_PAID_CAPABILITIES`). See the chat:batch bullet in [Subscription-first chat lanes](#subscription-first-chat-lanes-2026-11-26). |
| `prefilter` | groq → gemini → openrouter → sambanova → cloudflare | `llm:chat` | No paid; cheap pre-filter. cerebras removed 2026-10-02 (Cerebras deleted gemma-4-31b on 2026-09-03); cohere no longer chained; github removed. |
| `translate` | gemini → groq | `llm:chat` | Trivial task: SMALL FAST non-reasoning models first. Now **gemini → groq** — cerebras (gemma-4-31b deleted by Cerebras 2026-09-03), mistral (2026-09-12) and cohere (2026-10-02) were all removed. Reuses `llm:chat` keys but hits models the chat chains reach last. |
| `structured` | groq → gemini → anthropic → openai | `llm:chat` | cerebras dropped 2026-07-01: HTTP-200 malformed JSON (~4.6k/wk); cohere and openrouter dropped 2026-10-02. Only gemini and openai grammar-constrain JSON; groq is `json_reliability=unreliable` (since 2026-09-07), so on JSON requests it is walked after gemini. |
| `vision` | gemini → sambanova → openrouter → deepseek → openai | `llm:vision` | **2026-12-23:** the self-hosted `local` tier (Qwen3-VL) was removed. The regular walk takes the free keys of the whole chain in chain order (every free gemini key, then sambanova free, then openrouter free); paid keys (gemini, sambanova, openrouter, deepseek, openai, in chain order) are used only on the final `paid_only` retry, also when the chain has no live free key at all. A job with no answer goes back to the queue. Every picture goes to a cloud provider, gemini first; video and PDF only to gemini. **2026-09-12:** sambanova (free gemma-4-31B-it, verified on a real inline image) is a second free cloud pool after gemini; **deepseek-flash** (V4.1, native vision, ~$0.0002/image off-peak) is the paid tail — the first paid vision provider that actually holds keys (openai never had one). **2026-11-21:** a request with an inline video or PDF block walks only the models whose `ModelSpec.media_inputs` cover those kinds (today the gemini vision models; `reads_media`). See `docs/api.md` Vision. gemini now ROTATES vision across 3.5-flash-lite / 3.5-flash / 3.1-flash-lite (2026-12-28: retired 2.5 alias removed) (per-model free buckets). local led from 2026-08-31 until it was removed on 2026-12-23. anthropic dropped 2026-07-01: 400 "Unable to download the file" on Vera's image URLs (~1.4k/wk). Re-add once images are passed as base64. cloudflare tried and pulled same day 2026-07-04, see below. |
| `transcription` | **gemini** → groq → openai | `llm:audio` | **Reordered 2026-10-04 after a 15-clip bake-off on real voice notes (owner decision): gemini (`gemini-3.5-transcribe`) first, groq fallback; the self-hosted whisper was removed entirely** (chain item, service, provider, settings, proofreading pass). Numbers: gemini 1-3.4 s, 15/15 ok, most faithful / verbatim; groq `whisper-large-v3-turbo` 0.2-0.7 s but it normalizes surzhyk / Ukrainian speech into literary Ukrainian and made meaning errors; self-hosted faster-whisper 16-84 s, worst quality, one 180 s timeout. **Privacy:** on the gemini free tier Google may use submitted audio to improve its products; the paid tier ($0.005/min) does not. Earlier history: the self-hosted whisper led the chain on 2026-07-18 and was moved behind groq on 2026-07-26 after measuring 131-168 s per transcription with 35 timeouts vs 23 successes (groq 753-1150 ms), then behind gemini earlier on 2026-10-04 before its removal. `/v1/transcribe` route. |
| `embedding` | voyage → cohere | `llm:embed` | voyage primary; cohere fallback (embed-english-v3) |
| `speech` | gemini (`gemini-3.8-flash-tts`; `gemini-3.8-flash-lite-tts` via a `model` pin) | `llm:speech` | **New 2026-11-11 (owner: persona voice on the newest Google TTS).** Text → speech, `POST /v1/speech` (sync, not a `/v1/jobs` capability); `POST /v1/speech/stream` (2026-12-13) runs the same walk and streams the PCM while it is generated (`services/speech_stream.py`). **Paid gemini keys only** (`run_speech`, `require_tier="paid"`); a free key is never picked. Single-provider chain, no fallback. `providers/gemini_tts.py`. See `docs/api.md`. |
| `live` | gemini (`gemini-3.8-live`; `gemini-4-live` via a `model` pin) | `llm:live` | **New 2026-11-13 (owner: Gemini Live real-time speech-to-speech).** WebSocket call between caller and model (16 kHz in, 24 kHz out PCM), `WebSocket /v1/live`. **Paid gemini keys only** (`run_live`, `require_tier="paid"`); a free key is never picked. Single-provider chain, no fallback. `providers/gemini_live.py`. See `docs/api.md`. **2026-12-27: explicit pin only, `openai` (`openai/gpt-live-1.2`, `model: "gpt-live-1.2"`) via `live_pin_providers()` / `_EXPLICIT_LIVE`; not in the default walk, one key attempt, no fallback, paid `openai` keys with `llm:live`.** |
| `video` | gemini (`gemini-omni-1.2-flash`), heygen (`heygen-video-1`; chosen by the request's `provider`, needs `llm:video:heygen`) | `llm:video` | **New 2026-11-14 (owner: short video clips; Veo is gone from the Gemini API).** Prompt (+ optional reference image) → MP4, `POST /v1/video/jobs` (async only, not a sync route). **Paid keys of the selected provider only** (`run_video`, `require_tier="paid"`); a free key is never picked. No fallback between providers; `gemini` is the default. `providers/gemini_video.py`, `providers/heygen_video.py`. See `docs/api.md`. |
| `image` | gemini (`gemini-3.1-flash-image` default; `gemini-3-pro-image` and `gemini-3.1-flash-lite-image` via a `model` pin) | `llm:image` | **New 2026-11-21 (owner: image generation for SIM).** Prompt (+ up to 8 reference images) → image, `POST /v1/images/jobs` (async only, not a sync route). **Paid gemini keys only** (`run_image`); a free key is never picked. Single-provider chain, no fallback. `providers/gemini_image.py`. See `docs/api.md`. |
| `decision` | openrouter | `llm:decision` | Typed decision model (TypeSafe Jev) — **paid openrouter keys only**, `POST /v1/decisions` (not a `/v1/jobs` capability; see `docs/api.md`). `run_decision` reserves against the project and global caps. Jev is primary; on a Jev failure or a cap block (caller did not pin `model`), Inception Mercury Decide (`mercury-decide:free`, $0) answers on the same key, unreserved — owner decision 2026-10-03, because in a 2026-10-03 series on real Vera events (mean of 4 runs, 126 + 42 calls) it matched Jev on project (69% vs 66%) but was clearly weaker on importance (exact 30% vs 53%) and slightly on needs_action (76% vs 80%), so it is never the primary. |

`chain_for(cap)` raises `ValueError` on an unknown capability; the proxy rejects
unknown capabilities with HTTP 400 via `is_known_capability`. `scope_for(cap)`
returns the scope the **project** must hold and the **key** must carry.

> **Provider roster history.** Before 2026-07-04, `sambanova`, `nvidia` and
> `mistral` were in the chains but had no `DEFAULT_MODEL`, so `model_for`
> returned `None` and they were silently skipped — the chains lied about their
> breadth — and they were taken out. Re-add only with (a) a verified
> `DEFAULT_MODEL`, (b) a health probe, (c) a prod key test. Later removals:
> github 2026-07-10; mistral 2026-09-12 (free tier at a zero rate limit);
> cerebras keys are inactive (it stays in `chat:fast`/`chat:code` but was
> dropped from `prefilter`/`translate`); cohere and openrouter left
> `chat:fast`/`structured` on 2026-10-02 (cohere now serves embedding only).
> sambanova's keys were all revoked by SambaNova and deleted 2026-10-02; the
> provider stays chained but holds no keys.
>
> **sambanova re-added (2026-07-04).** All three criteria met: a real key
> (`api.sambanova.ai/v1/chat/completions`) returned 200 with `sambanova/Meta-
> Llama-3.3-70B-Instruct`, confirmed `x-ratelimit-limit-requests-day: 20` with
> a genuine ~24h reset (not a one-time trial grant — it renews daily for as
> long as the free program exists). 20 req/day/key is too thin to be a
> workhorse, so it sits at the tail of `chat:fast`/`chat:smart`/`chat:code`/
> `prefilter` as pure extra breadth; adding more sambanova keys adds up
> linearly (10 keys ≈ 200 req/day pool).
>
> **github re-added (2026-07-04).** Also confirmed live (real PAT with
> `models:read` scope, 200 OK on `github/gpt-4o-mini` via LiteLLM's `github/`
> prefix → `models.inference.ai.azure.com`). Its response headers
> (`x-ratelimit-limit-requests: 20000`, `renewalperiod: 60s`) are the backend
> Azure deployment's raw capacity, NOT GitHub's actual per-account cap — they
> are deliberately excluded from `extract_quota_headers`' auto-discovery
> (would silently over-report by ~100x). `quotas.py` instead uses GitHub's own
> documented per-account daily cap for the Free Copilot tier / "low" tier
> models: 150 req/day. `chat:smart` defaults to `gpt-4o-mini` too, not
> `gpt-4o` — GitHub's "high" tier models have a much stricter free-account cap
> and haven't been verified.
>
> **`chat:deep` added (2026-07-04).** A dedicated long-context/reasoning
> capability for NVIDIA's Nemotron 3 Ultra (550B MoE, 55B active,
> `nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b`) — 1M-token context (95%
> RULER@1M), strong agentic benchmarks (91% PinchBench), but **slow**: a live
> test measured ~27s for 5 output tokens on the free, oversubscribed pool.
> Unfit for any latency-sensitive chain, so it gets its own scope
> (`llm:deep`) and its own single-provider chain — no fallback, a miss is a
> 503 by design, not a silent slide into a fast/cheap model.
>
> NVIDIA's free tier is fundamentally different from sambanova/github: no
> rate-limit headers at all (only `nvcf-status: fulfilled`), and it's **1,000
> ONE-TIME inference credits** (not a renewing daily/monthly quota). LiteLLM
> also has no pricing entry for these models, so `cost_usd` is always `0` for
> nvidia calls — the usual `daily_cost_cap_usd` safety net is blind here. The
> only real guard is each key's `daily_limit` (request count).
>
> **kimi-k2.6/deepseek-v4-pro wired into chat:fast/chat:smart (2026-07-05).**
> The "silently convert to real pay-as-you-go billing" risk noted above
> assumed a payment method on file — **this account has none**, so once the
> 1,000 one-time credits are spent the key simply stops working (a real
> `402`/"add a payment method" error, same shape as any other exhausted free
> key going `mark_dead`), not an actual charge with nothing to charge
> against. Both models confirmed live with real, valid JSON output on a
> `response_format=json_object` test — `kimi-k2.6` (~1.4s) → `chat:fast`;
> `deepseek-v4-pro` (~7.4s, slower but chat:smart's latency budget is
> looser) → `chat:smart`. `nemotron-3-ultra` stays `chat:deep`-only — it's
> the one genuinely too slow (~27s+ seen live) for any synchronous
> capability.
>
> **`chat:deep` made async-only (2026-07-05).** Real production latency
> (Stepan2) was observed up to ~8 minutes — far past Cloudflare's edge
> timeout (~100s) and this broker's own `infra/nginx-aib.conf`
> (`proxy_read_timeout 120s`). The caller got a 504 while the broker was
> still waiting on nemotron and would eventually log a perfectly good `ok`
> that nobody was left to receive — `usage_log` had zero `http_status=504`
> rows despite the caller-visible failures, because the timeout happens at
> the proxy layer, before the broker's own response.
>
> `POST /v1/chat` now returns `410 Gone` for **every** capability (sync chat
> was removed 2026-07-10). Use the job API instead:
> - `POST /v1/deep` — same body shape as `/v1/chat` minus `response_format`
>   (nemotron isn't JSON-reliable, don't ask it for structured output).
>   Returns `202` immediately with `{job_id, poll_url, poll_after_s}`.
> - `GET /v1/deep/{job_id}` — scoped to the caller's own project (a job from
>   another project 404s, same as a wrong id). Returns `status`
>   (`pending`/`done`/`error`) and, once `done`, the same fields `/v1/chat`
>   returns (`text`, `provider`, `tokens_in/out`, `cost_usd`, `latency_ms`,
>   `key_label`, `request_id`).
>
> A drained queue backs this — `submit_job` only INSERTs a `pending` row and
> returns the `job_id` immediately; it does **not** run the call in-process.
> A background `dispatcher_loop`/`drain_once` per uvicorn worker claims eligible
> rows atomically (`UPDATE … WHERE id IN (SELECT … FOR UPDATE SKIP LOCKED)`, so
> workers never double-claim) and runs each through `run_chat`. Poll requests
> read straight from Postgres, so they work regardless of which worker answers.
> Because the work is a durable row rather than an in-process task, a job
> survives the worker that submitted it restarting — a `running` row whose
> worker died is re-queued by a later tick. See `docs/architecture.md` for the
> full drained-queue model.
>
> **NOTIFY-woken dispatcher (2026-07-12).** The dispatcher no longer hot-polls
> every 1s: `submit_job` fires `pg_notify('aib_jobs')` after the enqueue
> commits, and a dedicated LISTEN connection per worker wakes the loop
> instantly — claim latency drops from up-to-1s to effectively zero. The timed
> poll stays as a fallback (5s idle interval) so a missed NOTIFY (listener
> reconnecting, notify error) can only delay a job, never stall it. On SQLite
> (tests) no listener starts and the loop degrades to the old 1s poll.
>
> **In-flight dedup — identical resubmits return the existing job_id
> (2026-07-16).** Measured on prod: one client (Stepan, project 4) resubmitted
> the SAME vision payload up to **33×** (480 jobs/24h vs 156 distinct
> payloads); each job also retries up to 8× in the dispatcher — up to ~260
> provider attempts for one image. Fixed broker-side so clients need NO
> changes: `submit_job` computes `payload_hash` (md5 of
> `project_id:capability:` + canonical sorted-key JSON of the request, stored
> in `deep_jobs.payload_hash`, migration 010) and, if an identical job is
> already **in flight** (`pending`/`running`, created within the last 30 min),
> returns that job's id instead of inserting — and does NOT re-fire
> `pg_notify`. The window is wide enough to swallow the client's whole
> resubmit storm, narrow enough that a genuinely repeated question tomorrow
> gets a fresh answer. Done/error jobs never dedup — a retry after failure
> stays legitimate. Return shape is unchanged (an int job id), so the client
> just polls the one shared job. Graceful degrade: if the code lands before
> migration 010, the dedup SELECT fails once, logs a warning, disables itself
> for the process, and submits fall back to plain (duplicate-tolerant)
> inserts — no 500s.
>
> **Atomic on PostgreSQL (same release).** The lock-free look above is only a fast path. The
> insert transaction then takes `pg_advisory_xact_lock(0x5B5D, hashtext(payload_hash))`, looks
> again, and inserts only if no identical in-flight job appeared. Simultaneous identical submits
> therefore yield one job. SQLite (tests) has no such lock.
>
> **cloudflare tried in `vision`, then pulled the SAME DAY (2026-07-04).**
> Confirmed live (real token + account ID, 200 OK) against a garbage-bytes
> probe — but that only proved auth+connectivity. A follow-up test with a
> REAL base64 data-URL image (the exact format gemini/openai receive through
> this code path) 400'd: `"Unsupported image data"` (`code: 3010`). Workers
> AI's llava wants raw byte-array image input, not an OpenAI-style
> `image_url` — LiteLLM doesn't convert between the two for cloudflare. Left
> in the chain, it would be dead weight that always fails, exactly the
> "chains that lie about their breadth" problem the sambanova/nvidia removal
> note above already warns against. Pulled back out of `CAPABILITY_CHAINS`;
> `DEFAULT_MODEL`/`quotas.py`/`cooldown.py`/health-probe entries stay (same
> "known but not chained" treatment `github` got before its own prod key
> test). Lesson: a probe with placeholder/garbage payload only proves
> auth — always follow up with a real-shaped payload before trusting a chain
> addition.
>
> Not wired for `transcription` either — LiteLLM's cloudflare provider only
> implements chat completions (no audio submodule), and Workers AI's whisper
> endpoint has a different request shape LiteLLM doesn't speak; using it
> would need a raw HTTP call outside LiteLLM.
>
> Genuinely safer than nvidia in one respect: no card on file at all (so no
> silent-billing path), and the free tier ("10,000 neurons/day") actually
> renews daily — but it's a compute-unit budget, not a request count, so no
> honest `req_per_day` axis exists (see quotas.py).
>
> **Cloudflare needs an account ID, not just a token.** Its API URL is
> `https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}`
> — the account ID isn't a secret but must ride along with the key. Added a
> new nullable `api_keys.account_id` column (see `db/models.py`,
> `infra/sql/init.sql`) and `litellm_adapter.extra_for_provider()` builds the
> full `api_base` override from it at call time. **The trailing slash on
> `api_base` matters** — LiteLLM's cloudflare transformation does
> `api_base + encoded_model` with no separator; omit it and every call 404s
> with "No route for that URI".
>
> **Known gap (RESOLVED 2026-07-16):** the health monitor's `probe_all()`
> used to carry only `(api_key_id, provider, plain_token)` per key — no
> account_id — so cloudflare keys were not probed by the background monitor.
> `probe_all` now takes `(api_key_id, provider, plain_token, account_id)` and
> a dedicated cloudflare probe exists; see the 2026-07-16 "cloudflare health
> probe" note at the top of this file.
>
> **zai (Z.ai/Zhipu) added (2026-07-05).** Confirmed live, but only
> `glm-4.5-flash` — the bigger `glm-4.5`/`glm-4.5-air` both 429'd with
> "Insufficient balance or no resource package" on this account, so
> `chat:smart`/`chat:code` stay off this provider; only `chat:fast` and
> `prefilter` use it, tail position (2026-07-16: `prefilter` dropped and JSON
> requests now exclude zai — see the JSON_INCAPABLE note at the top; zai
> remains a plain-text `chat:fast` tail). LiteLLM DOES have a real (zero) price
> for `glm-4.5-flash` — `cost_usd` isn't blind here like nvidia/cloudflare.
> No rate-limit headers exposed and no documented per-account daily cap
> found, so `quotas.py` carries no invented axis (same reasoning as
> mistral above).
>
> **cloudflare added to `chat:fast`/`prefilter` (2026-07-07), previously
> vision-only.** Part of a live audit of every provider's model lineup
> (`docs/routing.md` research request: find cheaper/newer models for
> existing paid keys, and idle capacity on free ones). Confirmed live with
> the REAL strict Vera triage `json_schema` (not just `json_object`): valid
> JSON, ~1.6s, correct classification, `litellm.get_supported_openai_params`
> confirms `response_format` is genuinely supported (unlike zai). Uses
> `@cf/openai/gpt-oss-120b` — same model family already proven reliable on
> cerebras/groq. This was previously-idle free capacity (10k neurons/day, no
> card on file) — only `vision` used this key before.
>
> One other candidate from the same audit was tested live and REJECTED:
> - **`groq/llama-3.1-8b-instant`** (candidate to replace `gpt-oss-120b` for
>   more throughput per token-day budget) — failed the real triage
>   `json_schema` outright ("Failed to call a function. Please adjust your
>   prompt.") The 8B model can't reliably do this structured-JSON task;
>   `gpt-oss-120b` stays.
>
> Also surfaced by this audit: the paid **gemini `demoniwwwe`** key's
> prepayment credits are depleted (live `429 RESOURCE_EXHAUSTED` on both
> flash and pro) — blocks the key entirely regardless of model choice,
> needs a top-up at ai.studio (real billing action, not a code fix). The
> earlier flash → flash-lite chat:fast cost-swap proposal is deferred until
> the key is actually callable again to verify quality live. The paid
> **anthropic `default`** key remains dead from 2026-07-05's credit
> exhaustion (see below) — same category, same blocker (user top-up).
> **openai** has zero keys configured in prod at all right now — harmless
> (last in every chain, an empty pick just falls through instantly) but a
> dead link if no key is ever added.
>
> **Paid moved to the tail of every `chat:*` chain (2026-07-05).** Was:
> `deepseek` sat ahead of `openrouter`/`github`/`sambanova`/`zai` "for
> backfill speed" (a documented exception from when deepseek was the only
> tail addition). As free tail providers accumulated, this stopped making
> sense — a paid call could fire the moment the first ~5 free providers
> were saturated, while 3+ more free providers (all confirmed live)
> further down the chain went untried. Explicit operator choice: **slow
> but free beats fast but paid**. `deepseek`/`anthropic`/`openai` are now
> strictly the last 3 entries in `chat:fast`/`chat:smart`/`chat:code` —
> `test_strict_free_first` in `tests/test_chains.py` now covers all three
> (previously only `prefilter`/`structured`, which were already
> paid-last). `prefilter`/`structured`/`vision`/`transcription` were
> already free-first and untouched; `chat:edit`/`chat:deep` are
> deliberately narrow single-purpose chains, also untouched.
>
> **zai added to `JSON_UNRELIABLE_PROVIDERS` (2026-07-05).** Confirmed via
> `litellm.get_supported_openai_params(model="glm-4.5-flash",
> custom_llm_provider="zai")`: `response_format` isn't in the supported
> list at all. `litellm.drop_params=True` (broker-wide) silently strips it
> on every call, so the model never receives an instruction to emit JSON —
> a 100%-guaranteed `InvalidJSON` on any JSON-format request, not just "a
> meaningful rate" like cerebras/cohere/openrouter. Confirmed live (request
> `#871336`): 200 OK, unparseable body, correctly fell through to the next
> provider per the JSON quality gate — now demoted behind the JSON-reliable
> providers on any JSON-format request instead of being tried first.

## A pinned model stays on its own provider (2026-09-26 — superseded by exact pinning, see top)

`model` in the request body overrides the chain's default model. It does NOT
choose the key — `run_chat` walks the capability's chain as always and hands
the pinned string to whichever provider it picks. LiteLLM then routes by the
model's OWN prefix, so `model="openrouter/…"` went to OpenRouter carrying a
groq/gemini/cohere key. That 401 is classified `auth`, and `_penalize` answers
`auth` with `mark_dead` — one client request pinning an OpenRouter model could
have killed every healthy key ahead of openrouter in the chain (~20 on
`chat:fast`) before the walk reached the right one. Found 2026-09-26 while
answering how to call an OpenRouter router model through the broker. **It had
already fired once**, ~40 minutes before the fix went live: at 2026-09-26
07:12 UTC a SIN_HRM test job pinned `openrouter/openai/gpt-5.6-luna` and 19
keys were marked dead in two seconds (4 groq, 7 sambanova, 7 zai, 1 gemini —
OpenRouter answered each with 401 "Missing Authentication"). The monitor's
probe revived all 19 on its next ticks; chat:fast logged a burst of 69 errors
in 07:10-07:20 and vera lost 10 `structured` jobs in the window. The first
version of this paragraph said the bug had never triggered — that was wrong,
the audit log (`action='key.dead'`) showed it.

The (since removed) prefix-based pin resolver resolved the owning provider and `run_chat`
keeps the walk inside it:

| `model` in the request | effect |
|---|---|
| absent | normal walk, each provider's default model + rotation |
| `gemini-2.5-flash` (bare) | normal walk, that model on every provider tried — unchanged |
| `gemini/gemini-3.5-flash` | walk restricted to gemini |
| `openrouter/typesafe/jev-router` | walk restricted to openrouter |
| `anthropic/…` on a chain without anthropic | empty chain → nothing is sent to any provider; `/v1/jobs` still answers `202` and the job ends `status=error` (`no provider available … gave up after N retries`), not a 503 |

The prefix counts as a provider only when it is a key of `DEFAULT_MODEL`, so an
unknown prefix (`myorg/whatever`) is still treated as a bare model name rather
than emptying the chain. Native tool calls keep their stricter rule
(`tool_contract.tool_model_provider` raises for anything it cannot qualify).

## Scopes & the reserved lane

A key's `scopes` (JSONB array) gate which capabilities it can serve; the selector
filters `scopes ? :scope`. The project's `allowed_scopes` gate which capabilities
it may call. Both are checked per request against `scope_for(capability)`.

This gives a **reserved lane** without per-project key ownership (keys stay a
shared pool):

- A gemini key scoped only to `["llm:edit"]` serves **only** `chat:edit` — bot
  `llm:chat` traffic can't select it.
- Mark it `is_reserve = TRUE` and it's picked **last** within its group (see
  selector ordering). Shared edit keys (`["llm:chat","llm:edit"]`) serve first;
  the reserve is the safety net, fresh because nothing else touches it.

So Stepan's Coach always finds a working gemini key for JSON, even when the bot
has driven every shared gemini key into cooldown — and we never pinned a key to
a project. Set it up in the dashboard: edit the key, scopes = `llm:edit`, tick
**reserve**.

## Cooldown resolution — provider-signal first (2026-06-29)

When a call rate-limits, `cooldown_until(key_id, provider, error_msg)` picks
the parking duration most-authoritative-first:

1. **Provider retry-after hint** — if the error carries "Please retry in
   24.5s" / "retry after 30s" / "retryDelay: 24s" (Gemini, OpenAI, Google),
   honour it exactly. The provider knows its own window.
2. **Monthly account/plan cap** (2026-07-03) — `is_monthly_quota_error`
   detects "trial key" / "api calls / month" (Cohere trial: "You are using a
   Trial key, which is limited to 1000 API calls / month") → `next_utc_month_start`
   parks until the **next UTC calendar month**. Not a rate limit that clears
   in minutes/hours — the account's monthly allowance is gone until the
   provider's billing cycle rolls over.
3. **Daily-quota exhaustion** — if the error says "tokens per day" /
   "per day" / "daily limit" (Cerebras "Tokens per day limit exceeded")
   and gave no hint, park the key until **UTC midnight** when the daily
   quota resets.
4. **Per-hour request cap** (2026-07-01) — Cerebras "Requests per hour limit
   exceeded" → park to the top of the next UTC hour. Same anti-storm logic as
   the daily tier, one hour scale. See the full list under **Adaptive
   cooldown** below.
5. **Otherwise** — the adaptive per-provider backoff below.

Why: a daily-exhausted key used to get the flat 60 s adaptive cooldown,
recover, get picked again, fail again — a retry storm (~290 wasted calls
every 2 minutes on Cerebras) looping until midnight. Now it's parked once
until reset, so the selector skips it entirely and the storm is gone. The
per-hour tier fixes the same storm at hour scale.

**LiteLLM cohere exception-mapping bug (2026-07-03).** LiteLLM 1.89.3 maps
cohere's HTTP 429 quota response to `litellm.APIConnectionError` instead of
`RateLimitError` (confirmed live against a real exhausted key: exception
class `APIConnectionError`, `status_code=500` — both wrong; traces to
`litellm_core_utils/exception_mapping_utils.py`'s cohere handler losing the
real status code somewhere before the generic-fallback raise). Worse: cohere's
message body says "...higher **rate limits** at..." (with a space) — that
doesn't match `ratelimit`/`rate_limit` in `classify_provider_error`'s
`_RATE_LIMIT_SIGNS`, so it fell all the way through to generic `'error'`.
`_penalize` does **nothing** for `'error'` (no cooldown, no `mark_dead`) — an
exhausted key was retried on **every single pick with zero backoff**: 1447
wasted attempts in 17h before this was caught. Fixed by adding `"trial key"` /
`"api calls / month"` to `_RATE_LIMIT_SIGNS` (classification) and
`_MONTHLY_QUOTA_MARKERS` (cooldown duration) — both are message-body substring
matches, so they route around the wrong exception type entirely rather than
depending on a LiteLLM fix or version bump. Checked gemini/openrouter for the
same pattern: both already log correct `RateLimitError` — this was cohere-only,
not a general LiteLLM classification failure.

## Adaptive cooldown (2026-06-26)

The 429 cooldown is not a flat 5 min: it is provider-signal first (retry-after
hint, then UTC midnight/hour/month for quota messages — see "Cooldown
resolution" above) and falls back to the per-provider adaptive backoff below.
The base values are `ProviderSpec.cooldown_base_s` (`providers/provider_specs/`), read by
`routing/cooldown.py`:

| Provider | Base cooldown | Why |
|---|---|---|
| `gemini` | 60s | RPM window resets every 60s |
| `mistral` | 10s | 1 RPS, recovers instantly |
| `cohere` | 60s | per-minute trial limit |
| `cerebras`, `groq`, `voyage` | 60s | rolling RPM |
| `deepseek` | 30s | paid, fast quotas |
| `anthropic`, `openai` | 120s | paid, conservative |
| `openrouter` | 300s | `:free` overload can last minutes |
| `nvidia` | 300s | one-time credits + invisible quota |
| `sambanova`, `cloudflare` | 120s | tiny/invisible daily budget |
| `zai` | 60s | no visible quota |
| _(unknown)_ | 300s | safe default |

Exponential backoff: each consecutive 429 on the same key within a 1h
window doubles the wait (60 → 120 → 240 → 480 …) capped at 30 min.
Counter resets when the key has gone 1h without a 429.

**Anti-herd jitter (2026-07-02).** A provider's whole key pool tends to 429
together, so without jitter they'd all recover on the same tick and re-storm in
lockstep. Adaptive waits are stretched by a random 0-25% (`_adaptive_jitter`);
day/hour boundary resets get a random 0-90s offset (`_boundary_jitter`). Jitter
only ever LENGTHENS a wait — never shortens it — and is skipped when the
provider gave an explicit retry-after (we honour that exactly).

`cooldown_until(api_key_id, provider, error_msg)` resolves the `until`
timestamp most-authoritative-first:

1. **retry-after hint** in the message → wait exactly that.
2. **per-day cap** (`tokens per day`, `rpd`, …) → until UTC midnight.
3. **per-hour cap** — `is_hourly_quota_error()` (cerebras `Requests per hour
   limit exceeded`, 2026-07-01) → `next_hour_boundary()`, the top of the next
   UTC hour. Parking 60s just re-hit the wall and climbed the adaptive backoff
   one 429 at a time; the hour boundary parks a meaningful amount on the first
   hit. Self-calibrating off the provider's own message — no hard-coded
   per-hour rate.
4. **otherwise** → adaptive per-provider backoff (table above).

`services/llm_service.py` calls it on every rate-limit error.

## Selector — fair, anti-fingerprint ordering

`src/aibroker/routing/selector.py:pick_and_reserve(provider, scope, *, require_tier=None, project_id=None)`

```sql
UPDATE api_keys SET last_used_at = now()
WHERE id = (
    SELECT k.id FROM api_keys k
    WHERE k.provider = :provider
      AND k.is_active AND k.is_alive
      AND k.scopes ? :scope
      AND (k.cooldown_until IS NULL OR k.cooldown_until < now())
      -- daily_cost_used_usd/daily_used are reset-aware (FRESH_DAILY_*_SQL,
      -- see **Cost guard**) — a stale (non-today) value reads as 0, not its
      -- raw stored total.
      AND (daily_cost_cap_usd IS NULL OR fresh(daily_cost_used_usd) < daily_cost_cap_usd)
      AND (daily_limit = 0 OR fresh(daily_used) < daily_limit)
    ORDER BY
      k.is_reserve,
      COALESCE(k.id = ANY(:saturated_ids), FALSE),  -- over-quota keys pushed to back
      (k.id = :aff) DESC,                           -- cache-affinity tie-break
      random()                                      -- rotation within bucket
    LIMIT 1
    FOR UPDATE OF k SKIP LOCKED
)
```

`:saturated_ids` comes from the 15s TTL cache `_saturated_key_ids()`
(2026-07-12) — one query per TTL computes the 4-axis verdict for all keys by
joining `api_keys` with today's `usage_log` aggregate and a `defaults` VALUES
CTE built from `PROVIDER_QUOTAS`, so the check sees the right quota even when
auto-discover hasn't populated `discovered_*_limit` yet. `:aff` is the
affinity key id for (`project_id`, provider), or `-1` when none.

Why each ORDER BY column matters:
1. **`is_reserve`** — non-reserve keys first; reserved Coach safety net is last.
2. **saturated ids** — a key whose today's tokens/requests ≥ 95% of its cap
   (per-key `manual_*`/`discovered_*` or `PROVIDER_QUOTAS` default) sorts
   after clean peers. Soft sort, not a hard filter: when **every** peer is
   saturated the picker still returns one rather than fail the request.
3. **affinity** (2026-07-12) — the key that last successfully served this
   (project, provider) wins ties, keeping its provider-side prompt cache warm
   (deepseek prefix cache, gemini implicit cache — both per-account). A pure
   tie-break: never overrides reserve/saturation/WHERE filters.
4. **random()** — rotation among the rest. Replaced the LRU+`daily_used`
   ordering after we caught one workload-class (Coach JSON-heavy edits)
   monopolising the same handful of cerebras keys to token saturation
   while peers sat idle. Random distributes the next pick uniformly across
   eligible peers.

Atomic, race-free across replicas, advances LRU in one go. Postgres-only
(JSONB `?` + SKIP LOCKED + `random()`); exercised by the Postgres CI job.

**Hot-path performance (2026-07-02, superseded 2026-07-12).** The day
aggregate filters `created_at >= date_trunc('day', now() AT TIME ZONE 'UTC')`
(half-open range), NOT `created_at::date = today` — the cast was non-sargable
and forced a full seq scan of `usage_log` (450k+ rows, ~220ms) on **every**
pick. A vestigial `recent` (15-min per-key error count) CTE was also dropped —
computed and joined but never referenced in `ORDER BY`, pure scan cost. Since
2026-07-12 the aggregate no longer runs per pick at all — it lives behind the
15s saturation cache (see the dated note at the top), and the pick statement
itself touches only `api_keys`.

`mark_cooldown` normalises tz-aware datetimes to naive UTC — `cooldown_until` is
a naive `TIMESTAMP` and asyncpg rejects offset-aware values.

## Cost guard

`src/aibroker/routing/cost_guard.py:reserve_cost(api_key, project, estimated_cost)`
returns a unique reservation ID. `record_usage(reservation_id=...)` settles it
atomically; `release_cost(api_key, reservation_id=...)` handles cancellation.
See [budget-reservations.md](budget-reservations.md) for the durable ledger,
migration 030 and release limitations.

Three caps share one transaction lock: per-key daily/monthly, per-project
daily/monthly and global daily. All include outstanding holds; project/global
spend uses live usage_log totals, never the old admission cache.
Free-tier keys with `cost <= 0` skip the check entirely.

**Cap 0 refuses paid keys (2026-10-13).** `daily_cost_cap_usd = 0` on the project or on a key refuses a `tier="paid"` key before any reservation unless the model is registry-known free (`pricing == "free"`, passed to `reserve_cost` as `known_free_model`). An unpriced model estimates $0 too, so before this `used + estimate > cap` admitted it and its real cost landed uncapped. Free-tier and `trial` keys behave as before (master never refused `trial` at a $0 estimate).

**Monthly caps are enforced (2026-10-13).** `projects.monthly_cost_cap_usd` and
`api_keys.monthly_cost_cap_usd` were stored but never checked; now both are. Key level:
`monthly_cost_used_usd` is a second window beside the daily one, with the same lazy
reset. `FRESH_MONTHLY_COST_SQL` reads the counter as 0 unless `monthly_reset_at` equals
the first day of the current UTC month (`month_start_utc()`, bound as `:month_start`
via `month_params()`; no DB-specific `date_trunc`). `reserve_cost` debits the daily and
monthly windows and creates the durable hold in ONE transaction (both or neither); `release_cost`
refunds exactly the windows that were reserved; `record_usage` stamps `monthly_reset_at`.
The key pick (`pick_and_reserve`) excludes a key at its monthly cap through
`MONTHLY_CAP_OK_SQL`, exactly like the daily cap: cap 0 on a key excludes that key
whatever its tier. Project level: a live SUM over `usage_log` since the start of the UTC
month (step 2b of `reserve_cost`); cap 0 = free providers only, the same rule as daily.
There is no global monthly cap. The monitor's paid-key usability check
(`monitor._paid_key_usable`) honours the monthly cap too. Existing `monthly_cost_used_usd`
values were never reset; migration 019 backfills every key that has a monthly cap with
its real spend of the current UTC month, so the counter does not restart from 0. Other
keys read as 0 on first touch. Migration 019 (`api_keys.monthly_reset_at`) must be applied before deploy,
see **Schema migrations** in [deploy-ops.md](deploy-ops.md).

A project can read the spend these caps are checked against, split by capability and by day, from `GET /v1/usage` (see [api.md](api.md)).

**Which window blocked.** `CostGuardError.window` is `"daily"` or `"monthly"` (global is
daily). `llm_service.cap_message(window, free_only=)` turns it into the client text: daily is
`daily budget cap reached — retry after 00:00 UTC`, monthly is `monthly budget cap
reached — retry after the 1st of next month, 00:00 UTC`; with `free_only=True` (a cap of
exactly `0`) the text is the `$0` variant with no reset time (see api.md). `run_chat` returns
`BUDGET_EXHAUSTED` or `BUDGET_EXHAUSTED_MONTHLY` accordingly. `run_transcribe`
raises `TranscribeBudgetExhausted` (a `TranscribeFailed` subclass) with the same
text and a `retryable` flag, set when `selector.has_free_key` finds a free key
with `llm:audio` that may serve a later attempt.

**Durable reservation pattern (2026-11-16, local implementation).**
`reserve_cost` returns a UUID and admits under the shared budget lock before
any provider call. Successful and billed-rejected responses retain that hold
until `record_usage` atomically refunds the estimate, inserts usage, increments
actual counters and marks the UUID settled. Retries return the same usage ID;
changed settlement parameters are rejected. Explicit cancellation refunds by ID.
There is no release-before-booking gap. Ordinary and Vivix admissions see each
other's durable holds across keys, projects and UTC window resets. The shared
ledger is described in [budget-reservations.md](budget-reservations.md); PostgreSQL
validation is outstanding and no production migration has been applied.

**Embed, transcribe and decisions reserve too (2026-09-07).** `run_embed`,
`run_transcribe` and `run_decision` all call `_reserve_or_block` (a thin
wrapper over `reserve_cost`, plus the `cap_block` audit row and a `CapBlock`
usage row) before each provider call, so the project and global daily caps
apply on these lanes exactly as on chat — until then `reserve_cost` had a
single caller in the chat path and a paid embed or whisper key was gated only
by its own per-key cap. Whisper is priced per audio minute
(`estimate_transcription_cost` before the call, `whisper_cost` after). Free
keys still cost $0 and are exempt inside `reserve_cost`. **Speech (2026-11-11):** `run_speech` reserves the same way through `run_attempt`, with `estimate_speech_cost` before the call and the billed `tts_cost` after. **Live (2026-11-13):** `run_live` reserves `estimate_live_cost` for the whole session ceiling (the longest allowed call) and books `live_cost` after the session ends, using `GeminiLiveSession.billed_usage()` (larger of Google-reported and local PCM-byte estimate, so hang-up or time-limit calls are booked too); key rotation happens only while connecting. **Video (2026-11-14):** `run_video` reserves `estimate_video_cost` through `run_attempt` before the call and books `video_cost` after it. **Image (2026-11-21):** `run_image` reserves `estimate_image_cost` through `run_attempt` before the call and books `image_cost` after it.

**Daily counters that never reset (2026-07-03, found while fixing the above).**
`api_keys.daily_used`/`daily_cost_used_usd` were never actually reset day to
day — nothing wrote `daily_reset_at` forward. Confirmed on prod: a key created
six days earlier had `daily_used=51,921` (~8.6k/day) with `daily_reset_at`
still `NULL` — a "daily" cap was really a **lifetime** cap, permanently
locking a key out the first time it was ever crossed. Fixed with a lazy,
self-healing reset (no cron dependency): every read (`pick_and_reserve`'s
`WHERE`) and write (`record_usage`, `reserve_cost`) of these two columns
treats them as `0` if `daily_reset_at IS DISTINCT FROM CURRENT_DATE`, and
every write stamps `daily_reset_at = CURRENT_DATE`. The exact SQL fragment is
shared (not duplicated) as `routing.selector.FRESH_DAILY_USED_SQL` /
`FRESH_DAILY_COST_SQL` so the read-side check, the atomic reservation, and the
final-cost write can never disagree on what "today" means.

**Cost source** (`providers/cost.py:estimate_llm_cost`): LiteLLM's
`cost_per_token(model, prompt_tokens, completion_tokens)` pricing map, summed.
Unpriced models return 0 and are logged **once per model** — the guard must
never silently zero costs. (It did: `completion_cost(prompt_tokens=…)` lost that
kwarg in a LiteLLM bump on 2026-06-27, so every cost read 0 and all $-caps went
blind until 2026-07-01. The one-shot warning + a "known model costs > 0" test
now guard the regression.)

**Cache-aware pricing** (2026-07-02): `estimate_llm_cost` also takes
`cache_read_tokens`/`cache_write_tokens`, forwarded to LiteLLM's
`cache_read_input_tokens`/`cache_creation_input_tokens` kwargs. A cache read
(anthropic, ~0.1x input rate) now prices correctly instead of at the flat
input rate — before this, every anthropic call that hit its prompt cache
(see **Prompt caching** in [providers.md](providers.md)) had its `cost_usd`
over-counted (safe direction for the cost guard, but not the real bill).
`usage_log.cache_read_tokens`/`cache_write_tokens` (migration 006) persist
the activity; the project drill-down shows it as a **Prompt cache** card.

**Free-tier keys bill $0** (`services/attempt.py:_billed_cost`), except paid OpenRouter routes (see the 2026-10-15 note below).
`estimate_llm_cost` prices by MODEL — it has no idea whether the specific key
that served the call is on a free plan. A free cerebras/gemini/mistral key
calling e.g. `gemini-2.5-flash` gets the same nominal per-token price LiteLLM
would quote a paid caller, even though the free plan absorbs it at $0 real
cost. `_billed_cost(key, meta)` zeroes `meta["cost_usd"]` whenever
`key.tier == "free"`, applied once right after each provider call
(`run_chat`/`run_embed`/`run_transcribe`) so every downstream use — `usage_log`,
the dashboard's per-key/per-project spend, `daily_cost_used_usd` — sees the
real (zero) cost. (Regression: restoring real pricing in the fix above made
free-tier keys show non-zero "spend" for the first time — $5.26 accrued
across 51 free keys in a few hours before this landed. One-time prod cleanup:
zeroed `usage_log.cost_usd` and reset `daily_cost_used_usd` /
`monthly_cost_used_usd` / `total_cost_usd` for tier='free' keys.)

**2026-10-15 — OpenRouter override routes are not free.** A registry model with `provider="openrouter"` and `pricing="override"` and a positive `input_usd_per_mtok` or `output_usd_per_mtok` is billed at its registry rate even on a `tier="free"` key, because such a key can serve a paid route and debit prepaid credits. `_billed_cost(key, meta, model=...)` keeps `meta["cost_usd"]` for these. Zero-rate override models (e.g. `:free`) still bill $0 on free keys. A missing LiteLLM price does not zero a registry-priced route: `estimate_llm_cost` falls back to the registry rate when LiteLLM raises, and uses the larger of the LiteLLM and registry cost when both exist. `_prefer_reported_cost` replaces a reported `usage.cost` of 0 with that estimate.

> **Voyage is the one exception to "free tier bills $0" (2026-07-07).**
> Confirmed live via Voyage's own dashboard (Usage → Free Token tab): the
> whole `voyage-3` family (`voyage-3`, `voyage-3-large`, `voyage-3-lite`,
> `voyage-3.5`, `voyage-3.5-lite`, `rerank-2`, `rerank-2-lite`) shows **0
> used / 0 remaining** free tokens on our accounts — only the newer models
> (`voyage-context-3`, `voyage-4` family, `voyage-multimodal-3(.5)`) get the
> 200M free-token allocation. A `tier="free"` label on a voyage key does NOT
> mean $0 real cost: a real $0.51 invoice arrived for July while
> `usage_log` showed $0.00 for every single call, because `_billed_cost`
> zeroed it out unconditionally regardless of provider. Originally fixed by
> special-casing `key.provider == "voyage"` in `_billed_cost` to always bill
> the real LiteLLM-estimated cost — **but that carve-out was reverted the same
> day** once we switched the default model to `voyage-4` (below): voyage-4
> gets 200M free tokens/month (genuinely $0 under our run-rate), so a voyage
> free-tier key is now correctly $0 like any other free key, `tier` is the
> single source of truth again, and there's no voyage exception. If a voyage
> account ever burns its 200M monthly free allocation, flip that specific key
> to `tier='paid'` and it bills real cost from then on. (The carve-out had
> also become a latent landmine: LiteLLM currently has *no* price for
> `voyage-4`, so it books $0 anyway — but the moment LiteLLM ships a
> voyage-4 price, the old carve-out would have started billing the 200M free
> tokens as phantom spend.)
>
> **Switched to `voyage-4` (2026-07-07).** Live audit of real usage: both
> callers (Vera, Stepan2) run ~61M input tokens/month combined against
> voyage-3's $0-free ceiling — real ~$3.7/mo, invisible until the fix above.
> `voyage-4` gets 200M free tokens/month, comfortably covering that run-rate
> at $0. Confirmed live that `voyage-4` outputs the SAME 1024 dims as
> voyage-3 (no storage schema change needed) but is a genuinely different
> vector space — an old voyage-3 row compared against a new voyage-4 query
> vector produces a same-length, silently-wrong cosine score (both Vera's
> `brain_search/app.py:_cosine` and Stepan2's `rag.py:retrieve` only guard
> against differing LENGTH, not differing space). Every existing embedding
> in both projects must be re-embedded before/soon after this switch — see
> the one-off backfill scripts in each repo, run right after this deploy.
> `voyage-context-3` was also tested live and rejected for now: it 400s with
> `"requires enable_auto_chunking=True or input_type='query'"` — a different
> request shape our generic embed path doesn't send; worth a dedicated
> integration later, not blocking this fix.

**Peak/valley surcharge** (`providers/peak_pricing.py:peak_multiplier`; weekdays only since 2026-09-12 — `DEEPSEEK_PEAK_WEEKDAYS`, DeepSeek's pricing page says "Monday through Friday"): DeepSeek
charges 2x during peak UTC hours (01:00–04:00 and 06:00–10:00) from mid-July
2026. `estimate_llm_cost` multiplies the base price by that factor, so the
recorded cost and every $-cap reflect the real peak bill — the same daily budget
buys half as many peak deepseek tokens, and per-key/global caps trip 2x faster in
peak, throttling paid deepseek use without any routing change. Dormant until
`DEEPSEEK_PEAK_FROM` (set the confirmed date when DeepSeek announces it). If peak
deepseek volume ever grows material, the next lever is off-peak backfill
(client-side) or a peak-hours chain demotion — not built yet.

## Selection policy — the whole picture (refactored 2026-06-28)

Choosing which key serves a request is **deterministic, self-calibrating
rules** — no ML, no LLM-judge, and no hardcoded number as a *sole* source
of truth. Every provider-specific constant is a **seed** that real
observations override.

### Resolution tiers (highest wins)

| Signal | manual (operator) | learned (observed) | seed (code) |
|---|---|---|---|
| daily req/tok/in/out quota | `manual_*_limit` | `discovered_*` (response headers) | `PROVIDER_QUOTAS` |
| single-request size ceiling | — | `provider_observations` (from 413s) | `ProviderSpec.max_request_tokens` |
| cooldown duration | — | adaptive exponential backoff | `ProviderSpec.cooldown_base_s` |

A seed that's overridden by reality is a legitimate bootstrap, not a
crutch: it's used only until the provider teaches us the real value.

**Paid keys drop the seed tier entirely** (`quota_for_key`): `PROVIDER_QUOTAS`
are FREE-tier limits, so a `tier='paid'` key keeps only its explicit
manual/discovered axes — a paid gemini key no longer reads as 212% of the 1,500
free RPD. Its dollar budget lives in the separate `daily_cost_cap_usd` column on
the dashboard, not the quota bar.

**Discovered daily quota must be confirmed daily (2026-07-03).** Same root
cause as the cerebras/mistral seed fixes below, but at the auto-discover
layer this time: `extract_quota_headers` used to trust ANY bare (non
`-day`/`-1d`-suffixed) `x-ratelimit-limit-{requests,tokens}` header as a daily
figure. Groq's bare headers are **not** daily — confirmed live:
`x-ratelimit-limit-tokens=8000` resets in **~547ms** (a rolling TPM bucket) and
`x-ratelimit-limit-requests=1000` resets in **~1h33m** — neither is a 24h
window. A groq key logging 90k-170k real tokens/day against a stored "8000
tokens/day" `discovered_tok_limit` read 1000%+ saturated and showed fully red
on the dashboard while perfectly healthy (0 real 429s that day).

Fixed at the source: `extract_quota_headers` now only trusts a bare header as
daily when the provider's own `x-ratelimit-reset-{requests,tokens}` duration
is within `_MIN_DAILY_RESET_S` (20h) of 24h — otherwise it returns `None` for
that axis rather than mis-storing a sub-day bucket as `discovered_*_limit`.
Existing bogus rows (4 groq keys, `discovered_tok_limit=8000` /
`discovered_req_limit=1000`) were cleared on prod; the seed
`PROVIDER_QUOTAS['groq']` (14,400 req / 500,000 tok) now applies until a
genuinely daily-scoped header is observed.

Don't confuse this with groq's `max_request_tokens=8_000` seed
(`providers/provider_specs/groq.py`) — same 8k figure, entirely different axis: that one is
correctly a **single-request** size ceiling (a lone request bigger than
groq's TPM burst always 413s), not a daily cumulative cap. The bug was
specifically applying the header's rolling-bucket number to the *daily* axis.

### Per request

1. **Size filter** — `run_chat` estimates prompt tokens (≈chars/4) and
   drops providers whose effective ceiling (`min(learned, seed)`) can't fit
   it. groq (free TPM ≈8k) won't be offered a 24k Coach prompt. The request
   still reaches a provider that CAN serve it, so **the answer and its
   quality are identical** — only the guaranteed-failing attempts are
   skipped. If every provider is too small, it falls back to the full chain
   (never starves).

2. **Availability filter** (selector SQL `WHERE`) — active, alive, scope
   match, not in cooldown, under hard cost caps.

3. **Saturation soft-skip** (selector `ORDER BY`) — keys ≥95% on any quota
   axis (req/tok/in/out, resolved manual>discovered>seed) sink to the back;
   used only if every peer is also full. Verdict served from the 15s
   in-process cache (2026-07-12), not recomputed per pick.

4. **Cache affinity** (2026-07-12) — the key that last successfully served
   this (project, provider) breaks ties, keeping its provider-side prompt
   cache warm. Never overrides filters or the saturation/reserve ordering.

5. **Fair rotation** — `random()` among the healthy bucket so no key is
   burned first while peers idle.

### Self-learning the size ceiling

When a provider rejects a request as too large (`is_too_large_error`:
413 / context length / "request too large"), `run_chat` records the prompt
size into `provider_observations` (min of all rejections) and jumps to the
next provider — no wasted key retries. Next time, any prompt ≥ that size
skips the provider automatically. So if groq's tier changes, the broker
recalibrates from one rejection instead of waiting for someone to edit a
constant. Measured impact at rollout: ~108 guaranteed-failing groq calls/day
on chat:smart eliminated.

**Two guards against learning garbage** (added 2026-06-29 after a real
incident):

1. **Rate-limit ≠ size.** Groq's TPM 429 literally reads *"Request too
   large for model … tokens per minute (TPM)"*. `is_too_large_error`
   checks `_RATE_LIMIT_MARKERS` first and returns `False` if any match —
   a transient rate-limit must never teach a permanent size ceiling.
2. **Floor.** `record_too_large` refuses to store any ceiling below
   `MIN_LEARNABLE_CEILING` (4 000 tokens) — no real model rejects a
   200-token prompt for size. Without this, `LEAST()` had converged the
   learned ceilings of cerebras/groq/gemini down to ~210 tokens, so the
   broker skipped its three best free providers on essentially every
   prompt and dumped all traffic on mistral. Resetting the bogus rows and
   adding the floor restored free-first routing.

## Failure → next key → next provider

The orchestration lives in `services/llm_service.run_chat` (routes stay thin).
For each provider in the chain it tries **up to `_max_keys(provider)` keys**
before falling through — a direct client loops all of a provider's keys, and
free keys 429 constantly, so a single rate-limited key must not sink the
request. Default is 5; **gemini and cerebras are capped at 3** (2026-07-02):
their keys rate-limit in lockstep (gemini's ~20/day/model free cap, cerebras
rolling RPM), so a 4th/5th retry there rarely finds a healthy key and is pure
latency before the chain moves on. The selector hands a fresh LRU key each pick
and `_penalize` cools failed ones, so each retry gets a different key.

**Dynamic per-request attempt budget (2026-07-07, was a flat `12`).** The total
provider-call attempts for one request = `_attempt_budget(chain)` = the SUM of
every provider's key allowance across the actual chain ("try every key we have
before giving up"), bounded by an absolute runaway backstop `_MAX_ATTEMPTS_ABS`
(100; it was 60 until 2026-07-10, when chat:fast's key sum reached 61). This guarantees the paid tail (deepseek/anthropic/openai) is reached
before a 503 — a saturated provider yields no key and costs 0 attempts, so the
chain falls through to the tail fast. The old flat `12` predated the chains
growing to 14 providers: during the 2026-07-07 incident (cerebras+groq daily
quota exhausted, overflow saturating the free head) the cap was consumed by
early providers and long dialogs 503'd without ever reaching the paid tail. A
per-provider-call `timeout` (`_CALL_TIMEOUT_S`, uniform across every
key/provider; chat:deep gets its own 19 min since nemotron legitimately runs
minutes as an async job) is the companion safeguard: without it a hung
upstream would block until the client's own read timeout (a hard 504) instead
of the broker cleanly failing over. Past the budget the request 503s.
>
> **`_CALL_TIMEOUT_S` raised 45s → 60s (2026-07-07, explicit ask).** Applies
> uniformly to every key/provider. Trade-off worth knowing: Stepan2's own
> client read timeout for `chat:fast` is ALSO 60s (`llm_read_timeout_s`) — a
> single hung attempt at the new ceiling can now consume that entire client
> budget, leaving no time for the chain to fail over to the next provider
> before the CLIENT gives up (a 504/abort instead of a clean 503).
> `chat:smart`'s 90s client budget still has headroom for one hang + a
> fallback attempt. Flagging this rather than silently tightening `chat:fast`
> back down, since the 60s was an explicit choice.
>
> **LiteLLM's `timeout` kwarg alone is NOT reliable — confirmed live the same
> day.** Right after the 60s raise, Stepan2 started seeing genuine 504s
> (nginx's `proxy_read_timeout` cutting the connection). Live logs showed WHY:
> a zai key was completing normally (a real response, just JSON-invalid) at
> **90-180 seconds wall time** on a `timeout=60` request — LiteLLM never
> raised a `TimeoutError` at all. Whatever LiteLLM/the zai plugin does
> internally with the `timeout` kwarg isn't a hard guarantee. Fixed by
> wrapping `litellm.acompletion(**kwargs)` in `asyncio.wait_for(..., timeout=)`
> in `call_llm` — an independent, broker-side enforcement that doesn't depend
> on LiteLLM's own behavior. Confirmed live with a mocked never-returning call:
> `asyncio.wait_for` cancels it and raises `TimeoutError` at the exact ceiling.
>
> **`TimeoutError` classifies as `rate_limit`, not generic `error`.** A bare
> `asyncio.TimeoutError`/`TimeoutError` carries no message, so none of the
> string-substring signs above can ever match it — it would have fallen to
> generic `error` (no cooldown), hitting the same overloaded key again
> immediately with zero backoff, the exact failure mode this classifier
> exists to prevent. `classify_provider_error` now special-cases
> `isinstance(exc, TimeoutError)` → `rate_limit` before any string matching: a
> provider/key that's currently too slow is transient overload, not a dead
> credential, and `cooldown_until` resolves it via the provider's normal
> adaptive backoff (empty exception message doesn't match any quota marker).

**Exact-match response cache — translate (2026-07-02) + prefilter
(2026-07-12).** `run_chat` first checks `services/response_cache.py` for
deterministic capabilities — `is_cacheable` allow-lists `translate` and
`prefilter` (same inputs recur verbatim, and the answer for a fixed input is
stable). A hit returns immediately (`provider="cache"`, cost 0) with no
provider call; a success is stored (LRU, per-replica, in-process, keyed on the
full request signature incl. model/params) with a per-capability TTL:
`translate` 24h (a translation is stable for a day), `prefilter` 10 min —
prefilter classifies inbound lead messages, where identical short messages
('ok', 'thanks', emoji) recur heavily and the classification is
deterministic-enough at temperature 0, but the TTL stays short so a
prompt/threshold change rolls through quickly. chat/* is never cacheable —
non-deterministic.

**Skip size-filter on the small-prompt path (2026-07-02).** The learned-ceiling
size filter (`learned_ceilings()`, a DB round-trip) runs only when
`est_tokens >= MIN_LEARNABLE_CEILING`. Below the floor every provider fits by
definition, so chat:fast/translate (avg ~1k / ~370 tokens) skip the query
entirely — the highest-volume path no longer pays for a filter that can't change
the chain.

**JSON-reliable ordering (2026-07-02).** When `response_format` asks for JSON,
`run_chat` runs the chain through `deprioritize_for_json` first, pushing
the `json_reliability=unreliable` providers (cerebras, cohere, openrouter and — since
2026-09-07 — groq, whose JSON mode rejects our schema server-side) to the back
so the reliable providers lead. Cuts InvalidJSON at the source instead of
after a wasted call. Nothing is dropped (except zai, which cannot do JSON at
all), so a JSON request still reaches every other provider.

Per key:

1. `pick_and_reserve` (None → no more keys for this provider → next provider).
2. `reserve_cost` (CostGuardError → audit → next provider; caps are per-key/project/global; booking atomically settles the reservation; cancellation refunds by ID).
3. `call_llm`. Exceptions are classified by `classify_provider_error`:
   - rate-limit / 429 → `cooldown_until`: the provider's retry-after hint, else UTC midnight for a daily quota, else the per-provider adaptive backoff (`routing/cooldown.py`); **try next key**.
   - 401/403/auth → `mark_dead`, **try next key**.
   - other → log, **try next key**.
4. **JSON quality gate:** when the request asked for JSON (`response_format`
   type `json_object`/`json_schema`) and the body fails the structured-output check
   (`json_object` must parse to an object; `json_schema` must validate), the response is
   billed but treated as a failure → **next PROVIDER** (2026-07-02: was next
   key). Malformed JSON is a model property — sibling keys of the same provider
   re-mangle the same prompt, so retrying them just multiplied the wasted
   tokens ~5×. Deterministic, no LLM judge. Paired with gemini's
   `reasoning_effort=disable` in the adapter, which stops 2.5's thinking from
   eating the token budget and truncating the JSON.

Chain exhausted → HTTP 503. The first success returns text + meta, including the
chosen key's **label** (surfaced to clients for their cost/usage chip).

> **Two more real messages added to `classify_provider_error` (2026-07-05),
> both found by reading live logs, not guessed.** `_AUTH_SIGNS` now includes
> Anthropic's `"credit balance is too low"` — confirmed live, the `default`
> key had been failing ~2743 times/day, generic-`error`-classified (no
> `mark_dead`), so it kept getting picked and kept failing at zero cost to
> itself but real waste on every request whose chain reached anthropic.
> Billing exhaustion isn't transient, so it belongs in the same bucket as
> 401/403 — `mark_dead` stops real traffic from hitting it, and the
> monitor's own probe (independent of `is_alive`) keeps checking every
> `MONITOR_INTERVAL_S` and auto-revives it the moment credits are topped up.
>
> `_RATE_LIMIT_SIGNS` now includes DeepSeek's `"response_format type is
> unavailable"` — confirmed live, hit every single deepseek key identically
> (not one bad key, a provider-side feature outage), ~2510 wasted
> attempts/day. Not literally a rate limit, but the wanted behavior
> (throttle this key, don't `mark_dead` it — the credential is fine) is
> exactly rate_limit's.

> **A third message added, Voyage's "no payment method" (2026-07-07),
> confirmed live via `docker logs` (24h window).** Every voyage key
> (lev/verandapay/eatmeat/itstep/...) was hitting `VoyageException -
> "You have not yet added your payment method ... reduced rate limits of 3
> RPM and 10K TPM"` dozens of times/day, falling to generic `error` (no
> `429`/`401`/`403`/`auth` substring) — zero cooldown, hammered on every
> pick. The account isn't dead or unauthorized, just throttled to a lower
> ceiling, so `_RATE_LIMIT_SIGNS` now matches `"reduced rate limits"` →
> `mark_cooldown` using voyage's existing 60s `COOLDOWN_BASE_S` entry with
> adaptive backoff, instead of an instant zero-backoff retry storm.

> **`_AUTH_SIGNS` gains zai's "Invalid API parameter" (2026-07-07), found
> live during a real incident.** cerebras+groq hit their daily token quota
> unusually early (~10:38 UTC) and cooled down until UTC midnight — with
> our two highest-capacity free providers gone, overflow traffic from Vera's
> triage volume and Stepan2 hammered the remaining pool (72 keys: only 4
> alive-with-no-cooldown at the worst point) hard enough to surface a
> latent bug: zai key `eatmeat` failed 3141 of ~3189 attempts in 30 minutes
> (98.5%) with `ZaiException - "Invalid API parameter, please check the
> documentation."`, while every other zai key on the same account
> type/model succeeded normally in the same window — a persistent
> config problem isolated to that one key/account, not a shared zai outage
> or a rate limit. Was generic `error` (no `mark_dead`), so it got hammered
> with zero backoff on every pick that reached zai. `mark_dead` stops real
> traffic on it; the monitor's own probe keeps checking and auto-revives it
> once whatever's misconfigured on that account is fixed. The `zai/mbar`
> key in the same incident showed a normal `RateLimitError` — already
> correctly cooling down, no fix needed there, just genuine overload.

> **Narrow signatures moved to provider-scoped maps (2026-07-07).** Three of
> the fixes above were narrow, provider-specific strings — deepseek's
> `"response_format type is unavailable"`, voyage's `"reduced rate limits"`,
> and zai's `"invalid api parameter"`. Left in the GLOBAL
> `_RATE_LIMIT_SIGNS`/`_AUTH_SIGNS`, they risked mis-penalising an unrelated
> provider's healthy key on a superficially-similar message — most dangerously
> zai's, which is an `auth`/`mark_dead` verdict: a request WE built wrong
> eliciting "invalid api parameter" from some other provider would have killed
> that provider's key. They now live in `_PROVIDER_RATE_LIMIT_SIGNS` /
> `_PROVIDER_AUTH_SIGNS`, keyed by provider, and `classify_provider_error(exc,
> provider)` only applies them when the failing key matches (`_penalize`
> passes `key.provider`). The genuinely-generic signs (`429`, `quota`, `credit
> balance is too low`, …) stay global. Each fix is now surgical.

> **mistral's bare 401 is monthly quota, not a dead key (2026-07-10).** Live
> probe confirmed mistral returns `AuthenticationError - {"detail":
> "Unauthorized"}` with NOTHING in the text about quota — indistinguishable
> from a genuinely revoked key. But on our 7 accounts it's the monthly Vibe-
> plan call allowance being exhausted (confirmed via Mistral's admin console),
> and the key returns fine on the billing-cycle reset. It was classified
> `auth` → `mark_dead` (dashboard: "мёртв/auth failed") — technically true
> (401 = unauthorized *right now*) but misleading, and it recovered only via
> the monitor's periodic re-probe. Now handled **consistently across BOTH
> classification paths** (fixing a latent DRY gap — the request path and the
> monitor probe each classify errors independently and must agree):
> - request path: `_PROVIDER_RATE_LIMIT_SIGNS["mistral"] = ("unauthorized",)`
>   → `rate_limit`, and `cooldown.cooldown_until` has a provider-scoped
>   `_is_provider_monthly` rule → cools to `next_utc_month_start`, key stays
>   `is_alive`.
> - monitor: `health_probes` returns `("cooldown", 401, "monthly quota")` for
>   mistral (not `dead`), and `monitor.tick` parks it until next month on that
>   hint (not the token 5 min — else it re-cools every 5 min all month). The
>   monthly-vs-short decision is a pure `monitor._cooldown_end(hint)` helper
>   (unit-tested) so tick stays thin.
> Net: mistral shows the honest "monthly quota, resets DATE" cooled state, not
> "dead", and comes back automatically on reset. Assumption (documented):
> EVERY mistral 401 is treated as monthly — a genuinely revoked mistral key
> would stay cooled-and-retried-monthly rather than dead, which is harmless
> (still out of rotation). The durable answer is per-(provider, model) state
> (roadmap §3.1); this is the correct interim for the one provider it affects.

> **Model-gone (404) breaks to next provider WITHOUT penalizing the key
> (2026-07-10, roadmap Phase 0).** A vanished/unprovisioned MODEL is neither a
> dead key nor a rate limit: the key's OTHER models still work, and sibling
> keys of the same provider run the same dead model. Confirmed live: nvidia
> `kimi-k2.6` (chat:fast) started 404-ing "Function not found for account"
> ~30x/hr, and `deepseek-v4-pro` (chat:smart) began timing out at ~91s — both
> models silently vanished from our account's provisioning while nemotron
> (chat:deep) stayed alive. Two-part fix: (1) both dead models **removed from
> their chains** (nvidia stays in chat:deep only) — the real, immediate fix;
> (2) `is_model_unavailable(exc)` (litellm `NotFoundError` type, or "not found
> for account"/"model_not_found"/"does not exist" in the body) makes `run_chat`
> `break` to the next provider and record the error but **skip `_penalize`** —
> so a future model that dies mid-chain doesn't wrongly cooldown/mark_dead a
> key whose other models are fine. This is the interim, model-level fix for the
> drift problem; the durable one is the per-(provider, model) handler with
> its own liveness/cooldown/quota/timeout — see `docs/roadmap.md` §3.1.

## Final-retry paid escalation (2026-07-16)

**A job must not die while ANY paid key has budget.** Measured 2026-07-16:
during a 2-hour cerebras degradation storm, **148 jobs/hour** died `no
provider available (gave up after 8 retries)` while the paid deepseek tail
was mostly healthy — every one of their 8 attempts happened to land in
windows where the free keys were cooling AND the walk never reached a
pickable key. Free-pool storms simply outlast the 8-retry window.

The fix is a two-line contract between the dispatcher and the chain walk:

- `run_chat(..., paid_only=True)` (keyword-only, default `False`): the same
  chain walk — JSON reorder, size filter, attempt budget, booking, cache —
  but every `pick_and_reserve` demands `require_tier="paid"`, so free keys
  are invisible for this one request. Not a separate loop: `paid_only` only
  changes what tier the selector is allowed to hand out.
- `job_queue._execute`: when `row.retry_count >= _MAX_RETRIES - 1` (the final
  attempt before give-up) **and** `chains.has_paid_tail(capability)` (the chain
  reaches a paid provider — `chains.PAID_PROVIDERS` = deepseek/anthropic/openai
  — with a wired model), the job runs with `paid_only=True` and logs
  `final retry — paid tail only, job N`. Every earlier attempt stays
  tier-agnostic (free-first via chain order, as before).

Edge case stays honest: if the paid-only pick finds nothing (all paid keys
capped or dead), `run_chat` returns `None` and the job errors exactly as it
did before — the escalation guarantees the paid tail is *offered* the last
shot, not that an answer materializes without budget.

> **Refinement (2026-07-16, storm-honesty wave).** The escalation used to fire
> for EVERY capability, incl. `chat:deep` (nvidia-only, no paid provider) —
> `paid_only=True` there is a guaranteed no-op that forced the last free-lane
> shot to fail. It's now gated on `has_paid_tail(capability)`, so a paid-tail-less
> capability's final retry stays a normal free-lane walk.

### Per-request key tier (2026-11-21)

The client's `key_tier` field ([api.md, Key tier](api.md#key-tier-2026-11-21)) is passed from the job
queue to `run_chat` as `key_tier`, next to `paid_only` (`services/llm_service.py`). The job queue sets
`paid_only` on the final retry only for `auto`; the other two values are handled inside `run_chat`:

- `auto` (default): unchanged. Free-first walk, and the final retry escalates to the paid tail through `paid_only` when `has_paid_tail` is true.
- `paid`: `paid_only` is forced on for every attempt, so every pick demands a paid-tier key from the first attempt. No free-key attempt is made, and the final-retry escalation is not computed.
- `free`: every pick is restricted to tier `free` or `trial` (both cost nothing), never `paid`. The escalation never fires, not even on the final retry. If no free key can serve, the job is requeued as capacity frees up and ends with `no provider available for <capability> with a free key (key_tier=free)`.

Speech, image and video lanes already run on paid keys only, so `key_tier` is validated there (`free` is `422`) and not routed.

**Code map.** `routing/key_tier.py`: `KeyTier` (the literal type), `normalize()` reads a stored request's tier (missing or unknown → `auto`),
`paid_lane()` is the request-model validator that rejects `free` on the paid-only lanes (speech, image, video, live).

## Subscription-first chat lanes (2026-11-26)

`SUBSCRIPTION_PRIMARY` (JSON, default `{}` = off) names, per project, the subscription models and the chat lanes they serve first: `{"<project id>": {"model": "codex-sub/<verified model>", "capabilities": ["chat:smart"]}}`. An entry may give an ordered `"models"` list (codex-sub and/or claude-sub) instead of `"model"`; the first model that can serve now takes the job, and a failed one is not tried again. Allowed lanes: `chat:fast`, `chat:smart`, `chat:sales`, `chat:code`, `chat:edit`, `structured`, `prefilter`, `translate`, and `chat:batch` (2026-12-18, see below). `chat:deep` is never listed. Optional per-project keys: `max_concurrent` (the project's share of the codex lane, default 2), `queue_timeout_s` (how long a handed-off run may wait for a codex slot before the API fallback, default 20) and, for chat:batch only, `slot_wait_s`. Code: `services/subscription_primary.py`, `services/subscription_chain.py`.

- `primary_models(project_id, capability)` returns the ordered subscription models for a listed lane: the entry's `model` or `models`, else (chat:batch only) the lane default `CHAT_BATCH_SUBSCRIPTION_MODELS`. `primary_model` is the first of them, or None. Invalid JSON logs one error per raw value (the parse is cached per value, not repeated on every sweep) and turns the feature off.
- `wants_subscription(project_id, capability, req, models=None)` is true while an untried listed model remains (`models`, when given by a route queue, is its current subscription steps instead of the project's list) (`subscription_tried_models` on the request; a legacy `subscription_tried` mark without that list counts every model as tried), with no explicit `key_tier` and no pinned API `model`. A job that pins an API `model` keeps its own API path and is never sent to the subscription.
- `hand_off(row, project, req, notes=None, *, models=None, budgets=None)` runs in `services/job_queue.py::_execute` for the claimed chat job, before any API key is picked. `subscription_chain.request_problem` refuses first: client tools, client tool history, or a request that cannot be expressed as a subscription call (image input only with vision). Then `subscription_chain.choose` takes the first listed model that can serve now (see the next bullets). With none, it logs a warning and the job takes the API walk. Each skipped model adds its reason to `notes`. When it hands off, the same row becomes an `agent:codex` or `agent:claude` run (`pending`, `retry_count` 0) with the same prompt and `response_format`, `no_shell: true`, and the lane's limits (wall 180 s, idle 120 s, `deadline_s` = the job's age at handoff + 300 s, so a rotation to the next subscription gets its full time; chat:batch differs, see below). The original chat request is kept in `client_job.fallback_request`. An `AgentRunRow` is written (a re-handoff reuses the job's row: reset, event sequence continues), the worker is woken, and an audit row `subscription_first` is recorded. A job whose cancel was requested is never handed off.
- **`key_tier: "subscription"`** (2026-12-23, client contract in [api.md](api.md#key-tier-2026-11-21)): `services/subscription_only.py` holds the rules, `job_queue._run_subscription_only` runs them. `routes(project, capability, req, queue)` returns a `SubscriptionRoutes`: the subscription steps of the queue version active now (else `primary_models`), cut by `subscription_chain.allowed_models` to the client's `subscription_models`. Admission checks `request_problem` and `route_problem` and answers `409` before a job exists; `check_models` validates the ids. Every claim of such a job (`subscription_chain.subscription_only`) goes to `_run_subscription_only` before the API walk and returns there: handed off, requeued to wait, or ended with `subscription_only_unavailable`. `hand_off` applies the list again, quota failover checks it for a pinned job (`failover.compatibility_problem`), `reroute_to_batch` leaves such jobs alone, and `key_tier.normalize` raises for the tier, so no key walk can start with it. The stored request has no `max_tokens`: a dispatcher rolled back to a version without the tier ends the job with an `invalid job (KeyError)` error instead of walking API keys.
- **Spent quota of such a job (2026-12-24)**: `services/queue_quota.py` (`spent_quota`, `SpentQuota`) gives the earliest reset when all
  its subscriptions are out of quota. `job_queue._finish_unserved` ends the job with it, `_retry_unserved` on the last retry. The request key
  `subscription_quota_refusals` (model and account) is written by `subscription_primary.revert_to_api` after a `quota_exhausted` run. The
  accounts are `subscription_chain.project_accounts`, the same list `_account` picks from. See [api.md](api.md), "A queue job whose subscriptions are all out of quota".
- `subscription_chain.choose(project, models, tried, has_room)` walks the listed models in order and returns a `Choice` (the `Candidate` to take, the `skipped` reasons, and `lane_full`). A model is skipped, with its reason, when it is in `tried_models` (`already tried`), its route is off or not verified, the project may not use agent runs, no account of its provider is in the project policy, the agent policy forbids the model, `account_block` refuses, or its lane share is full (`lane share full`, which also sets `lane_full`). The account is `owner` for codex-sub (`CODEX_ACCOUNT`); for claude-sub, `agent.accounts.pick_account` picks one of the policy accounts.
- `subscription_chain.account_block(provider, account)` is a read-only preflight run per candidate, after the route checks and before the request is built. It returns a reason, so that model is skipped and the job stays on the API walk when: the billing gate is off (`paid_continuation_refusal("autonomous", ...)` with `AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF` for codex-sub or `AGENT_PAID_CONTINUATION_VERIFIED_OFF` for claude-sub; reason `billing gate: ...`); the latest `agent_login_status` report for that provider and account is a current `logged_out` (a stale or missing report does not block; a broken login is covered by the account-down pause, after which one job probes it again); or `quota_resets` shows an active quota or account-down pause for that account on that capability (reason `subscription account paused until <time>Z`). If the login or pause state cannot be read (reason `account state unavailable: <error class>`), the model is skipped too: job submission never fails. Known limit: a quota error for which the CLI gave no reset time records no pause, so later jobs are still handed off and fall back as before. Cost, on jobs that would otherwise be handed off: one primary-key read of `agent_login_status` and one query of recent run events.
- Helpers in `services/subscription_chain.py`: `entry_models(entry)` reads `models` (ordered) or `model`; `lane_default_models(capability)` parses `CHAT_BATCH_SUBSCRIPTION_MODELS` (a JSON list, default `"[]"` = no subscription, API walk only; chat:batch only); `tried_models(req)` returns the set of models already tried (None for the legacy mark); `request_problem(req)` is the expressibility check of `hand_off`.
- Lane share and slot wait (2026-11-27): `max_concurrent(project_id)` (key `max_concurrent`, default `DEFAULT_MAX_CONCURRENT` = 2) caps how many of the project's subscription-first runs may be queued or running in the codex lane. `_in_flight(s, project_id)` counts its `agent:codex` rows in `pending` or `running` whose `subscription_first` is set. On Postgres, `hand_off` first takes a per-project transaction lock (`pg_advisory_xact_lock(namespace, project_id)`, a two-int key with namespace `0x5B5C`, so it cannot collide with other advisory-lock users), so the count and the handoff cannot overshoot the cap across concurrent dispatcher tasks. At the cap it logs `lane share full` and returns False, and the job goes straight to the API walk without queueing; a chat:batch job is first deferred (`_defer`, as when `choose` already saw the share full), because `choose` reads the share without the lock and concurrent handoffs can fill it meanwhile. `queue_timeout_s(project_id)` (key `queue_timeout_s`, default `DEFAULT_QUEUE_TIMEOUT_S` = 20) is the slot-wait limit that `expire_overdue` enforces.
- A subscription answer finishes the job as a normal subscription job: flat rate, no `usage_log` row, the project's `$` cap untouched.
- `revert_to_api(job, client_job, outcome, error, now)` runs inside the terminal-event transaction in `agent/runs.py::append_event` for `run.failed` and `run.timed_out`. It restores the original chat request, appends the failed model to `subscription_tried_models` (and sets `subscription_tried`: model, outcome, error cut to 300 chars) and re-queues it on the same lane. The dispatcher then hands the job to the next listed model that can serve (a failed Codex run goes to Claude first when both are listed), and only when none is left runs the project's normal API walk for that lane, unchanged. The `$` cap still applies to that traffic. A run whose cancel was requested (`agent_runs.cancel_requested` or `deep_jobs.cancel_requested`) is never reverted: `revert_to_api` returns False and the run ends as usual. It also returns False for a `project_disabled` failure (see `expire_overdue`).
- `expire_overdue(now=None)` is the slot-wait and deadline sweep. It runs from `_sweep_subscription_first` in `services/job_queue.py` every 5 s (`_SUBSCRIPTION_SWEEP_EVERY_S`) in the LLM dispatcher loop, and at the start of `drain_once`. It does not depend on `SUBSCRIPTION_PRIMARY`: it runs its query even when the setting is empty, so it works even with no agent worker alive and also catches handoffs left over from before the setting was emptied. A subscription-first `agent:codex` or `agent:claude` run still `pending` (no codex worker slot yet) longer than its `queue_timeout_s` since the handoff (`run_after`), or past its `deadline_s` (counted from job creation: the age at handoff + 300 s; chat:batch + 900 s) (the codex lane is full or its worker is down, so nothing claimed it), gets a `run.timed_out` with `limit="deadline"` through the normal terminal path, and the job goes back to the API walk. It reads pending `agent:codex` and `agent:claude` rows of all projects but acts only on those with `client_job.subscription_first` set, never other agent runs. The limits are the ones stored on the job at handoff (`client_job.queue_timeout_s`, `deadline_s`), so removing the project from `SUBSCRIPTION_PRIMARY` does not change a handed-off job. Worst-case delay before the Gemini fallback starts: about `queue_timeout_s` + up to ~10 s (the sweep runs at most every 5 s and the dispatcher loop idles up to ~5 s), i.e. about 20-30 s with the default 20 s. A pending run of a project that is inactive or missing is not sent back: the sweep ends it as `error` with `error_code` `project_disabled` (no key picked, no `usage_log` row), whether or not `SUBSCRIPTION_PRIMARY` still lists the project.
- `without_fallback_request()` runs in `agent/runs.py::append_event`, in the same terminal transaction, once a subscription-first run ends for good: completed, cancelled, or failed without a revert. It drops `client_job.fallback_request` from the row, because the kept copy of the original request would otherwise double the row for the whole retention.
- `agent/executor.py::_wait_for_quota`: a subscription-first run never waits for a quota reset. It fails at once as `quota_exhausted`, which sends the job to the API walk.
- **chat:batch (2026-12-18, mass text analytics; first client SIM, project 21).** The chain is `gemini` (default model `gemini-3.5-flash-lite`, normal chat rotation). It is in `FREE_THEN_PAID_CAPABILITIES` (`routing/chains.py`): every free-tier key of the chain is tried first (`_every_free_key`: the free pass gets one attempt per live free key of the provider, at least its usual allowance; an empty or invalid answer moves to the next free key; a provider that refuses the request itself is not retried on its paid keys), then the paid keys; the paid pass stays under the project's `$` cap, and a cap block ends the job as budget exhausted. It is in `TEXT_ONLY_CAPABILITIES`: the submit refuses client tools, tool history, non-text parts and a `model` pin ([api.md](api.md#capabilities-for-v1jobs)), and forces priority `batch`. Its subscription list is the project's entry or, when none lists it, `CHAT_BATCH_SUBSCRIPTION_MODELS` (the lane default, `"[]"` = API walk only). Limits: `max_concurrent` (chat:batch default `CHAT_BATCH_MAX_CONCURRENT` = 2) and `queue_timeout_s` (120 s). `slot_wait_s(project_id, capability)` (`CHAT_BATCH_SLOT_WAIT_S`, default 600): while every usable subscription's lane share is full, the job is deferred (`pending`, `run_after` +15 s, `result_meta.pending_reason` = `subscription_lane_full`, no retry spent) until it is that old (counted from `result_meta.lane_since` when the operator reroute set it, else from creation), then it takes the API walk. A batch subscription run gets wall 600 s, idle 300 s and deadline 900 s from the handoff (`BATCH_*` constants in `services/subscription_primary.py`). The job's `result_meta` keeps `key_tier` (tier of the key that answered: free, trial or paid) and `routing` (`routing_meta` in `services/job_queue.py`: `subscription_tried`, `last_failure`, `skipped`; `null` when nothing happened); they are not fields of the poll response, the dashboard request drawer shows them. Operator reroute of jobs already queued: [deploy-ops.md](deploy-ops.md#chatbatch-settings-and-reroute-2026-12-18).

Owner decision 2026-11-26 for project vera: "Sol primary, Gemini fallback", after the $0.20 daily cap was spent by free-Gemini 429s falling through to the paid Gemini key. Activation and rollback: [deploy-ops.md](deploy-ops.md#subscription-first-chat-lanes-2026-11-26).

## Storm-honesty wave (2026-07-16)

A confirmed prod incident: a project's `$0.50/day` cap was spent, so
`cost_guard` cap-blocked ~8800 paid picks in 2h — but the cap-block path wrote
**no** `usage_log` row (only `audit_log action=cap_block`), so jobs died
invisibly as `no provider available`. The wave makes the guarantee come from
**honesty**, **not wasting the tiny budget**, and **free-pool resilience** —
never by exempting anything from the caps or raising them.

**Cap-block is visible + honest.** `_run_attempt`'s `except CostGuardError`
now books a `usage_log` row (`status=error`, `error_kind=CapBlock`,
`http_status=402`, `cost_usd=0`) exactly like any other attempt, alongside the
existing audit call. A project/global cap blocks every PAID provider
identically (`_run_attempt` returns `_Flow.BUDGET_EXHAUSTED`); a per-key cap
stays `NEXT_PROVIDER`.

**A cap-block downgrades the walk to free-only — it does NOT abort it**
(fix 2026-07-17). A project/global cap is a *cost* cap, and a free-tier
attempt bills **$0** (`_billed_cost`) so `cost_guard` exempts it — therefore a
cap-block must never stop a free attempt. But `deprioritize_for_json` sinks
the `json_reliability=unreliable` providers (cerebras/cohere/openrouter) BELOW the paid tail on
JSON requests, so on `BUDGET_EXHAUSTED` `run_chat` sets `require_tier="free"`
for the rest of the walk instead of returning: the identically-capped paid
providers now yield no key (pick returns `None`, no re-booked CapBlock) and the
sunk free providers get their turn. If the free tail is momentarily empty the
walk ends in a **retryable `None`** (free capacity recovers on cooldown/quota
reset), not a hard fail. The original whole-walk abort starved 14 idle cerebras
keys the moment Stepan's `$0.50` paid cap filled — jobs died `budget cap
reached` beside a healthy free pool. The honest hard-fail (`BUDGET_EXHAUSTED` →
`daily budget cap reached — retry after 00:00 UTC`, **no** further retries,
24h-throttled `budget:{project_id}` alert) is reserved for the `paid_only`
final retry, which by definition has no free fallback. `job_queue._execute`
still finalizes that path unchanged.

**Transcription follows the same rule (2026-12-13).** `run_transcribe` moves the
rest of its walk to free keys on a cap-block, as chat does. If no free key then
serves, it raises `TranscribeBudgetExhausted`. The sync `POST /v1/transcribe`
still answers `502` with the cap text. `key_tier=paid` never falls back to free.
An async transcription job ends at once with `error` and the cap message, plus
the throttled `budget:{project_id}` alert, unless a live free key with `llm:audio`
exists. If it exists but is only cooling or out of daily quota, the job is
retried as usual; on its last retry it ends with the same message and alert.

**A timeout is not billed to the admission cap.** A paid TIMEOUT used to book
the reserved estimate so the per-key cost cap saw the upstream spend (the
2026-07-12 `$122` gemini gap — real spend UNDERcounted). But under a `$0.50`
cap, a few ANSWERLESS timeouts booked at the estimate exhausted the whole day's
ADMISSION budget on zero answers. Every failed attempt now books `cost_usd=0`:
zero-cost booking atomically unwinds the reservation, so an answerless timeout leaves
`daily_cost_used_usd` untouched. The one exception is a Gemini image or speech call answered
with `usageMetadata` but no usable result: that row books the tokens Google counted. Real timeout spend is reconciled off the
provider invoice, out-of-band — not via the counter that gates whether the NEXT
answer runs. (Provider timeouts are NEVER shortened — an aborted call = wasted
tokens.)

**Free-pool timeout circuit-breaker** (`src/aibroker/routing/circuit.py`,
in-process, fail-open). `_penalize` calls `circuit.note_timeout(provider,
key_id)` on every timeout. The selector then: soft-skips a free provider with
`>= _TIMEOUT_STORM_MIN_KEYS` (2) keys in `providers_in_timeout_storm()` — pick
returns `None` with NO call sent, so the chain fails over cheaply (paid-tier
picks are exempt so the guaranteed-answer escalation is never starved); sinks
`recent_timeout_key_ids()` below healthy siblings in the pick `ORDER BY` (peer
of the saturation axis); and suppresses cache-affinity to a key that just hung.
In `cooldown.py`, a `TimeoutError` (60s wasted) escalates one strike faster than
a 429 (0s wasted) via `cooldown_seconds(..., timeout_bump=True)`, so a hanging
key drops out in ~2 strikes not ~5. `job_queue._MAX_CONCURRENCY` default 8→24
(slots are I/O waits; storm throughput was floored at 8×60s).

**Wall-clock gate on `run_chat`** (`_CHAT_WALL_DEADLINE_S = 18min`, non-deep
only). A storm walk (many providers × keys, each up to the 60s call timeout)
could outlast `job_queue._STALE_RUNNING_S` (25min) and be reclaimed +
re-executed by another worker (double-spend). The deadline is checked BEFORE
starting each new attempt — never mid-call (policy: no aborted calls) — and past
it `run_chat` stops starting attempts and returns `None`, so the job settles
before the reclaim window.

**It is a FINISH-BY deadline, not a start deadline (2026-09-12).** Asking only
"may I still *start*" silently assumed every call is ≤60s. Until 2026-12-23 the self-hosted local
vision was not: `_call_timeout("vision", "local")` was
`VISION_LOCAL_TIMEOUT_S + VISION_LOCAL_QUEUE_WAIT_S + 30` = **570s**
(2026-08-31), so an attempt started at minute 17:59 may legally run to 27:29 —
past the 25-min reclaim, and the job would then be executed twice.

This change is **preventive, not an incident fix**, and an earlier draft of
this paragraph got that wrong: it blamed the start gate for the ~1500s-wait
reclaims visible in `deep_jobs`. Those reclaims are real and recur daily
(2026-09-12, 24h: 12 vision + 14 chat:fast + 9 structured; 5-20/day/capability
back to at least 09-09), but the gate cannot be their cause — `chat:fast` calls
are capped at 60s and its walk stops at 18 min, so such a job is finished by
minute 19 and can never reach the reclaim. Those rows sat `running` for 25
minutes for a reason still unidentified (candidates: worker loss on deploy —
but 09-09..09-11 had no deploys; a stalled DB await outside any timeout — eight
`chat:fast` rows orphaned in the same second on 09-12 09:18 UTC fits a pool
stall). **Open item, owner-visible; the reclaim itself is the safety net
working, and `_finish`'s `started_at` guard discards the loser's result, so
correctness was never at risk — the cost is duplicated work and a 25-minute
delay before the job restarts.**

What the finish-by gate does fix is a dependency nobody stated: until 2026-12-23 a 570s
local attempt was always the *first* of a vision walk, because exactly ONE
local key carried `llm:vision`. The local model is removed (2026-12-23); every
non-chat:deep call now has the flat 60 s ceiling. Had a second vision-scoped local
key been added, the old start gate would have allowed an attempt that ends past
the reclaim. The gate now refuses an attempt whose own `call_timeout` would end
past the finish-by moment:
`_now() + call timeout > finish_by → stop` (since 2026-12-23 the call timeout is the
flat 60 s of every non-chat:deep call). For 60s
cloud calls that is the previous behaviour minus one minute; `chat:deep` keeps
its exact old semantics through `_DEEP_FINISH_BY_S = _DEEP_WALL_DEADLINE_S +
_DEEP_CALL_TIMEOUT_S` (5 + 19 = 24min &lt; 25).

**Transcription uses the same gate (2026-10-13).** `run_transcribe` checks `_now() + _transcribe_call_timeout() > finish_by` before each attempt. `finish_by` is 18 min (`_TRANSCRIBE_WALL_DEADLINE_S = _CHAT_WALL_DEADLINE_S`) and the per-attempt timeout is `max(TRANSCRIBE_TIMEOUT_S, GEMINI_ASR_TIMEOUT_S)`. Past the gate the walk raises `TranscribeFailed` (`502`) instead of starting another attempt. Before this, a storm walk could outlast the 25-minute stale reclaim and a second worker re-ran the paid whisper call.

## Embedding: retry same-provider keys, never cross providers (2026-07-02)

`run_embed` used to be a stark outlier vs `run_chat`/`run_transcribe`: **one**
`pick_and_reserve` call, **zero** retry — any failure raised `EmbedFailed`
(HTTP 502) immediately. Real driver: `voyage APIConnectionError` was 100% of
7-day embedding failures (621 calls) — a transient network blip, not a dead
key or a dead provider. One flaky connection killed the whole request with a
live pool of 6 voyage keys sitting unused.

Fixed to mirror the chat retry loop — `for _ in range(_max_keys(provider))`,
picking a fresh key each attempt (`_penalize` cools the failed one first) —
**but scoped to the single `provider` the caller asked for**. Unlike
`chat_for(capability)`'s multi-provider chain, embedding deliberately does
**not** walk to a different provider on exhaustion: `voyage-3` and
`cohere embed-english-v3` are different vector spaces, so a silent
voyage→cohere fallback mid-batch would write incomparable vectors into the
same index — a correctness bug, not a resilience win. `provider` stays
exactly what the client specified; only the key rotates.

`EmbedFailed` (all keys exhausted) → HTTP 502, same as before — now it means
"the whole provider is actually down", not "one key blipped once".

**`run_embed` reserves against the cost guard (since 2026-09-07).** Until
then the embed path booked real cost only after the fact via `record_usage`,
which was harmless while every embed key was free voyage ($0) and left project
and global caps blind to a paid embed key. It now calls `_reserve_or_block`
before each attempt, like `run_chat`.

**Prefer native structured output over the gate.** The JSON gate is a
post-hoc safety net. The *root-cause* fix is for the caller to send a full
`response_format={"type":"json_schema","json_schema":{…,"strict":true}}`
instead of a bare `json_object`: only gemini and openai grammar-constrain
generation, so with them the model *should not* emit invalid JSON and the gate
rarely fires. The broker forwards the schema byte-for-byte (`call_llm`) — it
can't invent one, so this win depends on the client sending it. groq,
cerebras, cohere and openrouter don't grammar-constrain, which is why they're
marked `json_reliability=unreliable` and deprioritized for JSON either way.

> **json_schema → json_object downgrade for deepseek (2026-07-07).** DeepSeek
> disabled the strict `{"type":"json_schema"}` sub-type server-side: a
> json_schema request 400s with `"This response_format type is unavailable
> now"` on every key (~2414 wasted triage calls in 6h), while plain
> `{"type":"json_object"}` returns valid JSON fine — confirmed live with all
> three shapes. This was quietly removing a whole paid-tail provider from
> service under load. The deepseek adapter (`providers/adapters.py`, see
> **Provider adapters** in [architecture.md](architecture.md)) downgrades
> json_schema → json_object in its `prepare()` before sending; the JSON intent
> survives and the post-hoc JSON gate + caller validation replace the lost
> server-side grammar enforcement. `litellm.supports_response_schema` is NOT
> usable as the gate — it reports deepseek supports json_schema
> (stale/optimistic), so the downgrade is broker-maintained and confirmed live.
> The provider-scoped `_PROVIDER_RATE_LIMIT_SIGNS["deepseek"]` cooldown stays
> as defence-in-depth. Remove deepseek from the set if it re-enables
> json_schema.

## 2026-10-03 routing bugfix batch

Fixes from the project review; each is pinned by a regression test.

- **Error classification** (`providers/provider_errors.py`). `classify_provider_error`
  goes exception TYPE / HTTP status first (`RateLimitError`/429 -> rate_limit,
  `AuthenticationError`/401/403 -> auth), then the phrase tables, then anchored
  word-boundary regexes. Bare `"401"`/`"403"`/`"auth"`/`"429"`/`"quota"`
  substrings no longer match ids like `req_4291x` or words like "author". A 4xx
  that is not 401/403/408/429 is neutral for the generic tables (a 400 mentioning
  "quota" is not a throttle). litellm mis-types some 429s (cohere -> status 500),
  so untyped / 5xx errors still use the phrase tables. The raw
  `RuntimeError("gemini-asr <status>: ...")` path is read via an anchored status
  regex. `http_status_of(exc)` returns the status the provider really sent.
- **Retry hints and per-(key, model) cooldown** (`routing/cooldown.py`,
  `routing/model_cooldown.py`). `parse_retry_after` honours hints up to 48 h
  (`MAX_RETRY_HINT_S`); Gemini's daily-quota `retryDelay: "39791s"` used to be
  dropped. `is_model_scoped_quota` recognises Gemini's per-day quota
  (`quotaId` ...`PerDay`...): `_penalize` parks only that (key, model) pair via
  `mark_model_cooldown` (table `api_key_model_cooldowns`, migration 014, extend-only
  upsert), not the whole key. `pick_and_reserve(models=[...])` skips a key only
  when it is cooled for every model of the request; chat rotation skips cooled
  models via `cooled_models`. Since 2026-12-13 it also recognises a PAID project's
  per-minute per-model quota (`quotaId=GenerateRequestsPerMinutePerProjectPerModel`, no
  `-FreeTier` suffix; the TTS models allow 10 a minute on tier 1): a busy TTS model must
  not park the paid key that also carries live calls. The free tier's per-minute quota
  and other 429s still cool the whole key.
- **Monitor probes** (`monitor.py`, `providers/health_probes.py`). A probe 429
  only ever extends `cooldown_until`. gemini, cohere, mistral and openrouter
  probe through free key-validation/list endpoints instead of spending metered
  calls (gemini free = 20/day/model). Paid providers, sambanova (quota-header
  discovery) and token-metered providers keep their 1-token generation probes.
- **`model_served` degradation** (`routing/selector.py`): only SQLSTATE 42703
  (missing column) disables the column for the process; transient DB errors go
  to the retry harness.
- **Embed model/provider guard**: `run_embed` raises `EmbedRequestInvalid` (HTTP
  400) when the model's provider prefix differs from `?provider=`, as chat does.
- **Hard timeouts**: `EMBED_TIMEOUT_S`, `TRANSCRIBE_TIMEOUT_S`,
  `GEMINI_ASR_TIMEOUT_S` (`asyncio.wait_for` on embed, whisper, chat
  transcription and gemini ASR), and `GEMINI_TTS_TIMEOUT_S` (60 s default) for the gemini TTS call. `GEMINI_VIDEO_TIMEOUT_S` (420 s default) is one ceiling over a whole gemini video generation (create, polling, hosted file, download), and `GEMINI_VIDEO_POLL_S` (5 s) is its poll interval. `GEMINI_IMAGE_TIMEOUT_S` (180 s default) is the one ceiling over a gemini image call (`GeminiImageTransport`); a read or write timeout raises `ImageTimedOut` (a `RuntimeError`) and does not cool the key; a timed-out paid call is never re-run and its hold stays until an operator resolves it (`ImagePaidTimeout`, see api.md, image section).
- **Response cache key** includes `response_format`, `tools`, `tool_choice`.
- **Reservations** settle atomically with usage, including zero-cost errors.
  Cancellation uses the shielded `_release_reservation`; failures retain a
  durable hold for reconciliation, rather than expiring at midnight.
- **`_prompt_chars`** reuses `content_chars` (`providers/context_limits.py`), so
  base64 images no longer count as text.
- **Learned size ceilings** (`providers/observations.py`) expire after
  `CEILING_TTL_DAYS` (14); a new rejection replaces a stale one. Still per
  provider, not per model.
- **usage_log**: `http_status` is the provider's real status (or NULL); the
  adaptive-backoff signal is `status = 'rate_limit'` (legacy `http_status = 429`
  rows still count). `is_timeout` is not a billing signal (answerless timeouts
  book $0).
- **Job queue**: dispatcher tick failures back off exponentially with one full
  traceback per minute; `_execute_guarded` logs bookkeeping failures; ValueError/
  TypeError/KeyError fail the job at once instead of 8 retries.
- **Gemini 3.x**: `temperature` is dropped in `_GeminiAdapter`.
- **Audio uploads** are read in chunks with a size limit before buffering.

## Content failures: EmptyBody / InvalidJSON (2026-10-04)

An `EmptyBody` (blank JSON reply) or `InvalidJSON` (unparseable reply) is a property
of the (model, prompt) pair, not of the key. Evidence: one Stepan `reply` prompt
(39k tokens, `response_format=json_object`, queued job) produced ~36 attempts over
13 minutes — per job run gemini-3.5-flash-lite `InvalidJSON`, then 3-4 deepseek
keys (18/19/24/100) all `EmptyBody` (http 200, 200-1200 output tokens, billed), and
the queue re-ran the job about 9 times with the identical outcome. 172 `EmptyBody`
rows on those four keys in 24 h.

Policy (`services/llm_service.py`, `services/job_queue.py`):

- **Walk.** The JSON gate returns `Flow.NEXT_PROVIDER` for both kinds: after the first
  one the walk moves to the next provider/model in the chain, never to a sibling key
  of the same model. The failed attempt is still billed (the input was charged) and
  an `EmptyBody` still feeds `circuit.note_empty_body` (the empty-storm reorder).
  `Flow.NEXT_KEY_EMPTY` and `_MAX_EMPTY_RETRIES` are gone. Trade-off: the
  2026-07-31 measurement (deepseek-v4-pro chat:sales, ~49% coin-flip empties that a
  same-key retry rescued) no longer gets that rescue — the next provider answers
  instead.
- **Verdict.** `run_chat` counts content failures and every other failed attempt
  (rate limit, timeout, 5xx, cap block, tool-contract miss, ...). If at least one
  content failure happened and nothing else failed, it returns `CONTENT_FAILED`
  (a sentinel next to `BUDGET_EXHAUSTED`) instead of `None`.
- **Job retry policy.** `CONTENT_FAILED` re-queues with the short budget
  `JOB_MAX_CONTENT_RETRIES` (default 1): the job runs, is retried once, then fails
  with "all providers returned empty/invalid JSON for this prompt (gave up after 1
  retries)". `None` (no capacity / transient errors) keeps `JOB_MAX_RETRIES` (8).
- **Why deepseek empties here.** On the thinking-keep path (JSON + prompt >=
  `_DEEPSEEK_JSON_EMPTY_CHARS`) `max_tokens` is already raised to 3000, and the
  empties still carry only 200-1200 output tokens, so it is not budget starvation:
  it is DeepSeek's JSON-mode empty-content behaviour on very large prompts (DeepSeek's
  own JSON-output guide warns that the model may return empty content). Big-JSON
  prompts already defer deepseek behind the free providers
  (`is_deepseek_big_json_prompt`); the fix here is to stop paying for it N times.
  The real lever stays caller-side (trim the system prompt).

### Gemini key 16 "auth_fail / BadRequestError" (checked 2026-10-04)

`api_keys.last_error` for key 16 is a real 402 `"Your prepayment credits are
depleted"` that litellm typed as `BadRequestError`: a genuine billing death, so
`auth` is correct (`_BILLING_DEPLETED_SIGNS`). The classifier is nevertheless
tightened: an exception without a `status_code` attribute whose message names a 4xx
(`Error code: 400`) is treated as a neutral client error too, so a 400 that merely
contains "unauthorized"/"forbidden" can no longer kill a healthy key. Explicit
bad-key phrasings ("API key not valid") and the billing phrases still win.

## Request rejected by the provider: HTTP 400 / 422 (2026-11-22)

Job 628563: Gemini answered 400 on every call (`The specified schema produces a constraint
that has too many states for serving`), and the walk rotated every key and requeued the job up
to 8 times while the poll showed `pending`. The trigger was `maxItems: 50` on an array of
objects in a `json_schema` (removing `maxItems` alone fixes it; `pattern` and `maxLength` were fine).

Classification (`providers/provider_errors.py`):

- `is_request_rejected(exc, provider)` is true when the provider refused the **request itself**:
  HTTP 400 or 422, or no status code and an `INVALID_ARGUMENT` body. It is false for anything
  `classify_provider_error` files as `rate_limit` or `auth` (a bad key, such as Gemini's 400
  "API key not valid", or a 400 whose body carries the JSON pair `"reason": "API_KEY_INVALID"`,
  stays an auth failure), for billing states, for a gone model
  (`is_model_unavailable`) and for an over-size prompt (`is_too_large_error`).
- Only a structured credential refusal marks a key. Free error text never does: the phrase
  "API key expired" is not a bad-key sign, and `api_key_invalid` inside a message
  string (quotes escaped) is not matched. The older phrases "API key not valid", "invalid api key"
  and "incorrect api key" behave as before.
- `is_bad_key(body)` runs a stricter test on a raw Google error body, for transports that raise no
  provider exception. It parses the body as JSON and is true only when `error.details[].reason` is
  `API_KEY_INVALID`; a non-JSON body is false. The raw Gemini image and unary TTS transports
  (`gemini_image.py`, `gemini_tts.py`) use it on the HTTP 400 body. A 400 that is not a bad key stays
  a refused request (`ImageRejected` on the image lane).
- An exception with a truthy `request_refused` attribute (`ImageRejected`) classifies as `error`
  before the phrase tables are read. Model reply text therefore never penalises a key.
- `rejection_message(exc)` returns the provider's own text: the JSON `message` when the body
  carries one, whitespace collapsed, at most 600 characters.

Flow verdict (`services/attempt.py`, `_handle_call_error`): `Flow.REQUEST_REJECTED`. The check runs
after the model-unavailable branch and before `_penalize`, so the attempt is booked in `usage_log`
as before, the key is **not** penalised or cooled, and the provider's message is logged with
secrets scrubbed. `run_chat` then leaves that provider without trying its sibling keys, because
they would refuse the same request, and moves to the next provider in the chain.

Outcome (`services/llm_service.py`): the first such rejection is kept as `RequestRejected(provider,
message)`. If every provider tried refused the request and nothing else failed (no other failures and
no content failures), `run_chat` returns it. If anything else failed, the usual outcome applies and
a later provider can still answer.

Job (`services/job_queue.py`, `_execute`): a `RequestRejected` outcome ends the job at once with
status `error`, no retry and no requeue. The error text is `provider <name> rejected the request
(HTTP 400): <provider message>`; `GET /v1/jobs/{id}` shows it in `error` (see [api.md](api.md)).

## Route queues (2026-12-18)

A route queue is a named, versioned list of model steps chosen by the owner. It replaces
"capability → chain from code" with "queue name → steps" for `POST /v1/jobs?queue=<name>`
(see "Route queues: `queue=` and `route`" in [api.md](api.md), after the async jobs section). Part B1 of the Office redesign:
the core (B1) plus the owner console API under `/management/queues` (B2, `services/queue_admin.py`;
see "Owner console route queues" in [api.md](api.md)).

**Code map.** `routing/queues.py` is policy only: `QueueVersion` (one version: steps, deadline,
concurrency cap, `legacy` flag; an agent chain also has `run_deadline_ms`, `longest_run_ms`, and `on_lane` for the chain of another lane), `QueueStep` (provider, optional exact model, tier, `timeout_ms`),
`QueueInvalid` (carries every broken rule in `problems`), `parse_steps` (stored JSON to steps),
`problems` (every rule the version breaks) and `validated` (raises `QueueInvalid` or returns the
version). `is_system` and `builtin_system_version` describe the system queues. `db/queue_models.py`
holds `RouteQueueRow` (name, kind, `active_version`) and `RouteQueueVersionRow` (one row per
version). `services/route_queues.py` reads and runs them: `resolve(name, fresh=)` (the version a job runs now:
cached at submit, read fresh by the worker; `QueueUnavailable` when a non-system queue cannot be read
at that moment), `for_capability` (the system queue of `chat:fast` / `chat:smart`), `clear_cache`,
`queue_slot(queue, deadline_at, walk_s)` (the concurrency lease) and `route_payload` (the `route` object of a job).
`services/job_queue.py` `_walk_on_queue` runs
the walk under the lease and under the one deadline (for an agent chain the slot wait ends earlier, see "Agent chains").
`services/llm_service.py` `run_chat(queue=, trace=, deadline_at=)` walks a queue; `routes/proxy.py` and
`services/job_queue.py` take `queue=` on submit and set `route` on the job. For a request to an agent chain, `routes/proxy.py` `_on_agent_chain` chooses the lane, and the submit answer (`ChatJobSubmitResponse`) carries `wait_s`. The worker applies the same lane through `route_queues.for_job`. An image (`has_image`, `providers/media_inputs.py`), an inline video or PDF, or `capability=vision` runs on lane `vision`, only on the steps with vision; subscription steps verified for image input stay for an image and are left out for a video or PDF. Such a rerouted request (`QueueVersion.rerouted`) does not use the response cache: its key does not know the chain.

For subscription steps, `services/subscription_primary.py` records the handoff time.
At the terminal event, `subscription_route` appends the selected provider, routing model,
elapsed milliseconds including worker wait (null for older handoffs without a timestamp)
and outcome to `route.steps`. A successful step sets `route.chosen`. Only separate evidence
from the worker can establish `model_served`. After a failed step the dispatcher preserves
attempts across subscription and API fallback within the same queue version. A new version
starts its own trace.

**System queues.** `chat-fast` and `chat-smart` mirror `chat:fast` and `chat:smart`. With no active
version in `route_queues`, the broker runs the built-in version 0 (`builtin_system_version`, flag
`legacy`): exactly the old capability walk (free-first, JSON and deepseek reshaping, affinity), so
`capability=chat:fast` callers see no change. `legacy` versions skip `validated`; they are the
capability chain itself (6 steps for `chat:fast`, 60 s per call). Any other queue has no built-in
version: no active row means unknown (404).

**Steps.** A non-system version has 1..6 steps (`MAX_STEPS`, so queues can copy the 6-step vision and `chat:fast` chains), walked in the owner's order with no reshaping and no
affinity. Each step has its own `timeout_ms` (at least 200): a call gets what is left of the step
budget, and a timed-out step moves to the next step at once. In an agent chain a call gets its whole step budget (see "Agent chains"). The first three steps (`DISTINCT_HEAD`) must use
distinct provider/model/tier/follow-latest combinations. A provider may serve multiple models. A step may pin a
`model`, which must serve the capability (or the provider must have a model for it); `tier` is
`free`, `paid` or any key. When `json_required` is set, every provider must return JSON.

**Deadline.** `deadline_ms` is the stored value. For a `request_type` or `system` queue it bounds the whole walk, and the sum of the step timeouts may not exceed it. An `agent` chain has a run deadline instead, `run_deadline_ms`: the larger of `deadline_ms` and the sum of its step timeouts plus `AGENT_SERVICE_MS` (30 s). It is computed on read; stored rows are not rewritten. `_walk_on_queue` sets one `deadline_at` (monotonic, now + `run_deadline_ms`) before the slot wait, and `run_chat(..., deadline_at=)` gets only what is left of it. Waiting for a slot eats into the deadline, it does not add to it. A queue job whose stored `deadline_ms` is 60 s or less fails at once with no retry, with the error `route queue <name>: no step answered within <N> ms` (`N` is `run_deadline_ms`). Longer queues may requeue unless they interleave API and subscription steps.

**Agent chains.** A step of an `agent` chain may start until the run deadline, and a started step gets its whole `timeout_ms`. A free API call is not cut by the run deadline or by the 60 s general per-call timeout (`_call_timeout`); the 18-minute walk limit (`_CHAT_WALL_DEADLINE_S`) still applies, once per claim: `job_queue._wall_at` counts it from `started_at` and passes it as `wall_at`, so slot waits and all API blocks around a subscription step share it. A claim therefore ends before `_STALE_RUNNING_S` (25 minutes) lets another worker run the job again; API steps that sum to more than 18 minutes are cut there. A subscription step keeps its own wall and idle limits (`full_step` in `subscription_primary.hand_off`). Its `deadline_s` is capped at the run deadline, which only stops a run no worker has claimed by then: the executor checks it before the start, never during the run. A paid attempt (a paid step, a paid provider or a paid key) may start only while the stored `deadline_ms` has not passed, and is cut when it passes; within a step it starts only in the first 60 s and runs at most 60 s (`_call_timeout`), as before agent chains had their own run deadline: `paid_grace_ms` is the extra time, `run_chat(paid_until=)` the limit, counted for the whole chain also when a subscription stands between its API blocks. After it an open-tier step uses free keys only, a paid step gets the trace outcome `deadline`, and a chain nobody answered ends instead of a retry with a fresh clock. So the longer run time adds no spending. One pass ends within `longest_run_ms` (run deadline plus the longest step); the submit answer reports it, rounded up to seconds, as `wait_s` (see [api.md](api.md)).

**Concurrency.** `max_concurrency` is the number of leases a queue hands out at once, shared across workers in Redis: one sorted set per queue (`aib:qslot:<name>`), member = holder id, score = that holder's own expiry in Redis server time. `lease_acquire` (`routing/shared_state.py`) is one Lua script (drop expired leases, check the limit, add the holder), so two workers cannot both take the last slot. `lease_release` removes only the caller's own lease, so a late release after expiry never frees a slot another holder took. For an agent chain, `_walk_on_queue` ends the slot wait at the run deadline minus `walk_s` (the total time of its API steps), so a chain that gets a slot still has the time of all its API steps. The lease then lasts the remaining run deadline plus `walk_s` and the 30 s margin. If no slot frees before that point, the trace records `queue_busy` and there is no walk. A worker that dies holding a lease frees it when its own lease expires (the remaining deadline, plus `walk_s` for an agent chain, plus 30 s). With Redis off or failing, leases are kept per process.

**Owner.** `owner_project_id` is stored for the console (B2) and is not enforced in B1: any project with the lane's scope may submit to any queue, and the worker does not check it either. NULL = shared.

**Rules checked on read.** A version is refused when any rule fails: name pattern (lowercase, digits, `.`, `_`, `-`, at most 64), capability in the job lanes except `chat:deep`, steps 1..6, steps 2-3 distinct providers, models that serve the capability, JSON-capable providers when `json_required`, `timeout_ms` at least 200, and sum(`timeout_ms`) at most `deadline_ms` for a `request_type` or `system` queue (an agent chain has no such check: its run deadline includes its steps). `hedge_after_ms` is refused (not executed yet). `data_policy` and `budget_usd_day` are stored but not enforced by the B1 walk. Subscription steps (`codex-sub`, `claude-sub`) are checked by `_subscription_step_problems` (see "Subscription steps" below); `opencode-sub` is in `SUBSCRIPTION_PROVIDERS` too, like `codex-sub` and `claude-sub`. A refused active row makes a non-system queue unknown; a system queue falls back to its built-in version (logged as an error).

**Subscription steps.** A step with provider `codex-sub`, `claude-sub` or `opencode-sub` must carry a `model` of its own subscription (for example `codex-sub/gpt-6.2-astra`, `claude-sub/claude-sonnet-5-5` or `opencode-sub/<name>`). An `opencode-sub` model that is not in the list yet is accepted while no list has been read (`list_unread()`, see [Models](opencode-login.md#models)). `_subscription_step_problems` (`routing/queues.py`) enforces these rules: the queue's capability must have a subscription route (`subscription_primary.PRIMARY_CAPABILITIES`); and a queue whose first step is a subscription step needs a run deadline of at least 30000 ms (`run_deadline_ms`, which is `deadline_ms` for a queue that is not an agent chain). An agent chain's run deadline includes 30 s of service time, so this rule never binds there.

**OpenCode steps (2026-12-27).** `opencode-sub` is an ordinary subscription provider, like `codex-sub` and `claude-sub`. Its steps follow the rules above in any queue whose capability has a subscription route, and its models come from the subscription's own list (see [Models](opencode-login.md#models)). They take the client's tools when the job has them (see [Tools of the client](opencode-login.md#tools-of-the-client)). The dispatcher's second look on `agent.office.qa` runs the chain without the OpenCode steps (`agent/opencode_qa.py` `for_request()`).

**Owner order.** The dispatcher runs steps in saved order. If `_interleaved` sees a subscription after an API,
`_walk_ordered` walks each contiguous API block under the shared deadline, then evaluates the next subscription
with its original account, scope, quota and timeout checks. An unavailable subscription (including a busy lane)
falls through to the following step. A successful handoff stores the next step index and queue version in the
private fallback request. If the subscription fails, the worker resumes there, retaining the route trace.
A changed queue version stops the job. Exhaustion ends the job without replaying earlier API blocks.
Leading-only subscription chains still use the original subscription rotation and step budgets. A queue without subscription steps never uses the hand-off, the project's `SUBSCRIPTION_PRIMARY` list is not used for queue jobs, and capability jobs without a queue are unchanged. For queues with subscription steps, the run deadline (`run_deadline_ms`, which is `deadline_ms` for a queue that is not an agent chain) starts when the job is created and covers worker wait, subscription steps, and the API walk. The dispatcher forwards the remaining time to each phase. When the deadline is spent, the job ends without starting another provider. This also applies if the queue acquires a concurrency slot after the deadline. In an agent chain a step that started before the deadline keeps its own time (see "Agent chains").

**Tables and rollout.** Migration 039 creates `route_queues`, migration 040 `route_queue_versions`
(036-038 are reserved by open PRs). Apply both before deploying the code; see
[deploy-ops.md](deploy-ops.md#route-queues-migrations-039-040-2026-12-18). Submit reads are cached for 10 s per process. The worker reads the queue fresh before each walk and runs the version active now; a retired or unknown queue fails the job (`unknown route queue`). A read error serves the built-in version of a system queue; for any other queue,
submit answers 404 and the worker requeues the job (`QueueUnavailable`), never running it on a guess. `ROUTE_QUEUES_ENABLED` (default `false`: off until the owner turns it on) makes `queue=` answer `503`, and
capability calls never read the tables, so every existing call keeps its built-in route. A read error on a system queue also runs built-in version 0
(the route before this feature).

## Queue admin code map (B2)

`services/queue_admin.py`: `StepIn` and `VersionIn` (request models), `list_queues`, `get_queue`, `create_version`, `activate`, `rollback`, `check`, `stats`, `health`.
`routes/management.py` handlers: `console_queues`, `console_queue`, `console_queue_stats`, `console_queue_draft`, `console_queue_check`, `console_queue_activate`, `console_queue_rollback`, `console_health`.

`GET /management/queues/{name}/stats` returns `last_served_model` from the latest successful job in the requested window with a confirmed served model for that exact queue. It returns `null` when that evidence is absent. The `answered` entries continue to group jobs by their chosen routing step.
