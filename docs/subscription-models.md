# Subscription models in the universal jobs API

For the project-specific sampled video route see [Video recognition](video-recognition.md).

OpenCode Go models (`opencode-sub/<name>`) come from the subscription's own list while OpenCode runs are on; see [opencode-login.md](opencode-login.md#models).

`GET /v1/models` (the Broker catalog endpoint; there is no
`/v1/models/catalog` route) includes explicit route ids such as
`claude-sub/claude-sonnet-5-5` and `codex-sub/gpt-6.1-sol`. Each row retains
its distinct `id`, `owned_by`, `capabilities`, `source: "broker"`,
`billing_type: "subscription"`, and `price` with `kind: "subscription"`,
`input_usd_per_mtok: 0`, `output_usd_per_mtok: 0`, and
`subscription_fee_excluded: true`. These zeroes describe variable token cost;
they do not claim the subscription itself is free. Each subscription row
has `available: true` only after its exact id is in the owner-confirmed
`AGENT_SUBSCRIPTION_VERIFIED_MODELS` list (or, once the owner's model table holds subscription rows, its `verified` flag there, see [model-table.md](model-table.md)); a Codex row additionally needs its
separately approved worker route enabled. A client merging catalogs should key by `(source, id)`, not the
bare `name`: an API model and subscription model can have different billing.

Two lists, two meanings. `AGENT_SUBSCRIPTION_VERIFIED_MODELS` is the allow-list: only its IDs
are allowed to select, and that is what `available` reports. `AGENT_SUBSCRIPTION_TESTED_MODELS`
is the proof: a JSON object from catalog id to evidence (`{"capability": "job id or note"}`),
surfaced as `tested` and `evidence` on the row. It is informational only and never gates
selection, so a tested ID missing from the verified list stays unavailable. Vision evidence
`attachment:<job>` means file-attachment input was proven, not native image input.
`subscription_model_evidence()` (`src/aibroker/providers/subscriptions.py`) parses it; malformed
input logs an ERROR and is treated as empty, and the catalog is unaffected.

The settings lists in this section are the seed of the owner's model table. The api seeds its
subscription rows at start; from then on the table decides which models are listed and usable, and
the owner adds a model with a probe from the console instead of editing the settings. The probe of a
subscription model runs on its own worker (`agent/model_probe.py`). See [model-table.md](model-table.md).

To keep a job on subscriptions only, with an optional list of exact models, send
`key_tier: "subscription"` ([api.md](api.md#key-tier-2026-11-21)).

Submit using the existing `POST /v1/jobs?capability=chat:fast` and the ordinary
`ChatRequest`, setting `model` to the exact catalog id. The response keeps
`job_id`, `poll_url`, and `poll_after_s`; poll the existing `GET /v1/jobs/{id}`.
The job goes to the dedicated CLI worker and is never inserted into a normal
provider fallback chain. `provider` on success is `claude-sub` or `codex-sub`;
`model` and `requested_model` are the requested route id; `model_served` is
`null` until the CLI supplies
independent served-model evidence, and
`cost_usd` remains null. A successful subscription attestation is reflected in
`billing_type: "subscription"`. Quota waits stay pending on the same account;
there is no API-billed fallback. A Claude Code weekly or session cap (for example "You've hit
your weekly limit - resets Oct 15, 8pm (UTC)") is such a wait: the job stays pending until the
stated reset, or ends `failed` with `error_message` `quota_exhausted: <limit wording> (reset ... is past the job
deadline)` if the request deadline (`deadline_s`, default 6 h) falls first.

For `claude-sub`, the account is chosen once at submit from the project's effective policy:
provider-filtered account-only choices, or the legacy dashboard/env account list. Among eligible
accounts without an active quota pause, the least busy is picked; ties keep policy order. If all
are paused, the one whose pause ends first is picked. The poll response reports the bare worker id
as `account_id`. A started run never changes account; see
[agent-runs.md](agent-runs.md#multiple-claude-subscription-accounts).

Codex subscription requests are no longer serialized across the broker. They run concurrently up to
the worker's concurrency (`AGENT_CONCURRENCY_CODEX`) and share the subscription's usage limits, so a
`quota_exhausted` result waits on the same account rather than falling back. Because the processes
share one `auth.json`, start-ups are serialized (an `__codex_auth__` lease held until the first completed model call) whenever the
file's `last_refresh` is older than 4 days or unreadable, so a rotating refresh token is never
refreshed twice at once; see `agent-runs.md`.

Every catalog row now has a `job_request` field. Subscription rows report
`max_tokens.accepted.const: 1024` and `temperature.accepted.const: 0.7`, both
with `forwarded: false`: omit these fields, or send exactly those defaults.
For example, `max_tokens: 16` fits the generic `ChatRequest` range but is
rejected by the subscription route before enqueue. The same contract marks
tools and tool history unsupported by default, and streaming unsupported. OpenCode subscription models are the exception: their tools are on while OpenCode runs are on (see [Tools of the client](opencode-login.md#tools-of-the-client)). Codex input images are accepted
only for separately verified vision model IDs. JSON schemas cannot contain
references. These values come from
the same constants and validator used by `POST /v1/jobs`.

Access requires the capability's existing scope plus `llm:agent`, the effective project gate,
and a permitted CLI model/account pair. Legacy projects use the env allowlist OR dashboard enable,
with a nonempty dashboard model/account policy overriding `AGENT_PROJECT_POLICY`. Converted
`accounts-v1` projects use only their dashboard enable/account selection: disable or no selected
accounts never falls back to env. Their selected accounts admit provider catalog candidates, still
subject to ordinary route verification and feature gates. `claude-sub/owner` and `codex-sub/owner`
are separate grants; the worker receives the bare account id for the matching capability. All
projects fail closed until the first successful access-snapshot load. The worker rechecks these, and `GET /v1/jobs/{id}` and
`GET /v1/deep/{id}` recheck them on every read, as do the agent run reads
(`/v1/agent/runs/{id}` and `/events`). The configured list of
subscription candidates is `AGENT_SUBSCRIPTION_MODELS` (JSON object keyed by
`claude-sub`/`codex-sub`). `AGENT_SUBSCRIPTION_VERIFIED_MODELS` uses the same
shape and must be a subset. Malformed or inconsistent input exposes no
subscription models. `AGENT_SUBSCRIPTION_VISION_VERIFIED_MODELS` is an
independent subset of verified subscription IDs (`codex-sub` or `claude-sub`); its default is empty. Only entries
in that list gain the `vision` capability and image input in the catalog.
The direct diagnostic agent route can be used to verify an input image before
enabling its exact model ID. Compose uses the `default` sentinel when no override is
provided. Prod 2026-11-12: `claude-fable-5-2` (Claude Fable 5.2, added in Claude Code 2.1.321 and its
default Fable) was added to both prod lists after live checks on both Claude logins (team and
max: `served=claude-fable-5-2`) and Broker job 612962 (`claude-sub/claude-fable-5-2`, done,
`model_served: claude-fable-5-2`, billing `subscription`, account `claude-2`). It also answered
on the then-pinned CLI 2.1.296, which only warns `unrecognized_model`; the pin moved to 2.1.322
the same day so the CLI knows it. Codex was re-checked the same day: the account's
`models_cache.json` lists exactly the eight configured IDs, no new model.
The Claude Code pin moved to 2.1.354 on 2026-12-23.
The default verified list contains only the completed Claude Sonnet
smoke model; other candidates remain unavailable until confirmed by a live run. The default Claude
candidates are `claude-sonnet-5-5`, `claude-opus-5-5` and `claude-haiku-5-5`; the last two are listed
with `available: false` until a live check. Fable is not listed.
The default Codex candidate list contains the eight picker-visible exact IDs
of the owner's Codex account: `gpt-6.1-sol`, `gpt-6-astra`, `gpt-6.1-terra`, `gpt-6-sol`,
`gpt-6-luna`, `gpt-5.6-sol`, `gpt-5.6-terra`, and `gpt-5.6-luna`. Seven came from the Codex App
Server `model/list` on 2026-10-12 (`hidden: false`). `gpt-6.1-terra` was added on 2026-11-06 from
the Codex CLI 0.162.1 model cache of the same login (`$CODEX_HOME/models_cache.json`, fetched
2026-11-06T19:43Z, `visibility: list`), after live checks on prod: `codex exec -m gpt-6.1-terra`
answered "pong" and, with `--image=`, described a yellow PNG as "yellow"; Broker job 605181 (text)
and 605183 (client tool `get_word` round-trip, first as a project-12 canary) completed. To find new
models later, read only the `slug` / `visibility` fields of that cache in the `agent-worker-codex`
container. Hidden internal and legacy entries (`visibility: hide`, e.g. `gpt-reserve`,
`codex-auto-review`) are not Broker candidates.
Account-aware discovery supports adding a candidate; it does not prove a run
will complete. Add each exact ID to the verified list only after a successful
live subscription run. Which models an account offers is shown in
[Models an account offers](#models-an-account-offers); the owner still adds each
new model with a probe. These lists do not grant project access. A project may enumerate exact CLI ids or,
with explicit owner approval, use `"models":["*"]` to admit only configured
candidates for the requested Claude or Codex provider. The account allowlist
still applies. The universal jobs route also requires the global verified-model
check; direct diagnostic agent runs have their own CLI model guards. Never infer subscription
availability from API-model catalogs. The default Codex
route is disabled by `AGENT_SUBSCRIPTION_CODEX_ENABLED=false`. Enabling it
requires separate approval of its sandbox profile and a live CLI canary.

## Models an account offers

`refresh_listing` (`agent/model_listing.py`) reads which models a worker's own login offers.
No model turn runs.

- Claude Code: the `models` of the `initialize` control answer, read by `claude_session` in
  `agent/quota_probe.py`. `parse_claude_models` keeps the exact `resolvedModel` ids. Aliases
  such as `opus` or `default` are not ids and are dropped; a `[1m]` suffix is removed.
- Codex: `model/list` over `codex app-server` (`probe_codex_models`).

The worker calls `refresh_listing` after `refresh_quota`; `probe_models` does the read, at most once per
`LISTING_REFRESH` (1 h). `LISTING_TIMEOUT_S` (40 s) bounds the Claude read. A failed read keeps
the previous list and its date.

The list is stored under the key `listing` (`LISTING_KEY`) of `agent_login_status.model_discovery`,
as `{checked_at, models}`. It is kept apart from `candidates` and `proof`, so it never changes
selection, queues or the model table. No migration is needed. It is not controlled by
`AGENT_SUBSCRIPTION_DISCOVERY_ENABLED`, because no generation runs. `stored_listing`
returns it as a `ModelListing` and drops a list read before the current identity start.

`GET /management/subscriptions` shows it as `account_models` (`AccountModels`). It holds three
separate facts. Do not merge them.

- **Offered.** The model is in `models`, a list of `ListedModel` entries (`id` is `provider/model`).
  It comes from the last list the worker read. `missing` lists the catalog models this account
  does not offer.
- **Catalog.** `catalog` is `verified`, `unverified` (in the catalog, no passed probe) or `absent`
  (not in the catalog). This is the Broker-wide status. It says nothing about this account.
  An `absent` model is shown in the model list but not admitted: the owner probes it there, which
  is a real subscription call.
- **Proven.** `proven_at` (UTC, or null) is the last time this very account answered with the model.
  It is the later of two proofs:
  - the worker's own proof (`ModelEvidence`), which counts only if it is not older than the
    identity start, and
  - the last completed subscription run of this account, read by `account_run_proofs(since, now)`
    (`agent/model_runs.py`) within `RUN_PROOF_WINDOW` (7 days, the retention of finished jobs).

The identity start is `identity_since` (`AccountLogin.identity_since`). It is the start of the
login the account is known to be. See [subscription-logins.md](subscription-logins.md).

A run counts only if all of these are true:

- It completed on subscription billing.
- Its `model.observed` event has kind `response`, so the vendor's answer named the model.
- Its last `run.started` is at or after the identity start. A run that started before it does
  not count, even if it answered after it.
- The answer comes after that last `run.started`. A run may move to another account, so
  earlier events do not count for the new one.

With no known mailbox, `identity_since` is null and nothing is proven: `proven_at` is null.
This happens when a logged-in CLI names no mailbox. Once the same mailbox is named again, the
identity starts then, so runs from the gap do not count.

`account_run_proofs` takes only the identity start per account, not the console sign-in sessions.

`served_as` accepts the exact id or its dated release. For example, `claude-sonnet-5-5-20261101`
proves `claude-sonnet-5-5`.

Codex reports only the model configured for the thread (`thread_config`), so Codex runs never
count. Only the worker proof gives a Codex model a date.

`current` is true only when the login state is `ok`, the CLI names its mailbox, the list was read
since that mailbox is known, and the list is not older than `LISTING_CURRENT_FOR` (3 h). The list is read hourly. A failed read is retried at every login
check, every 5 minutes, so 3 h means two hours of failed reads. Otherwise the list is only the
last known one, and `missing` is not a present fact either. After a sign-out the field is null,
because the list is cleared with the login.

A changed mailbox is seen at the next login check (every 5 minutes). Until then the page still
shows the old login.

Performance: the proof query took about 65 ms on production on 2026-12-23 (67k events, 7k runs).

### What a chooser sees

`current_offers()` (`agent/offered_models.py`) joins the current lists of all signed-in accounts
into `Offers`. `offered(id)` answers per model:

- `true`: at least one account offers it.
- `false`: every signed-in account of the provider has a current list (`listing_current`) and none
  names the model.
- `null`: unknown. Nobody is signed in, or a list is missing or older than 3 h.

It is computed when a page is read, so the screens follow the accounts without an edit of the
settings or of the model table:

- `GET /v1/models`: a subscription row has `offered`. It does not change `available`: clients refuse
  a saved model by `available`, and one incomplete list must not stop them. A client leaves models
  with `offered: false` out where a person or a program picks a new model.
- `GET /management/models`: a subscription row has `offered`. A model that an account offers and the
  table does not have is added to the answer with `source: "account"`, off and not probed. No row is
  written. The owner's first action on it (the probe) creates the row.

It is display only. Submit, queues, `follow_latest`, project grants and the worker do not read it: a
chain or a saved setting with a model that is no longer offered keeps running it. New models are not
written to the table by themselves, because an enabled row, even unverified, is a candidate
that a project with the `*` grant may run directly.

`shares_limits_with` of an account in `GET /management/subscriptions` names the other accounts of the
provider that are the same real subscription (equal `subject` of the current quota reading, see
[Which subscription a login is](subscription-logins.md#which-subscription-a-login-is)). They spend the
same limits. `[]` means no other; null means the identity is unknown.

Read-only check on production, 2026-12-24: the model table is in effect (17 subscription rows).
Both Claude logins offer the same 14 ids, now with claude-opus-5-6 and claude-sonnet-5-6, which the
owner added and probed on 2026-12-23. The two logins are one subscription. Codex offers
gpt-6.3-astra, which is not in the table, and does not offer gpt-5.6-sol and gpt-5.6-terra.

Being offered is not proof that a run completes. The list depends on the CLI version as well as
on the login, so a model released after the pinned CLI is missing until the pin moves.

Read-only check on production, 2026-12-23: with the pinned Claude Code 2.1.322 both Claude logins
(`owner`, `claude-2`) offered the same 12 ids: claude-fable-5, claude-fable-5-1, claude-fable-5-2,
claude-haiku-4-5-20251001, claude-haiku-5-5, claude-opus-4-6, claude-opus-4-7, claude-opus-4-8,
claude-opus-5, claude-opus-5-5, claude-sonnet-5, claude-sonnet-5-5. Neither offered
claude-opus-5-6 or claude-sonnet-5-6. The Claude Code changelog adds both in 2.1.354, so they are
unconfirmed for these logins until the pin moves. The Codex login (CLI 0.171.0) offered
gpt-6.3-astra, gpt-6.2-astra, gpt-6.2-sol, gpt-6.1-terra, gpt-6.1-sol, gpt-6-astra, gpt-6-sol,
gpt-6-luna and gpt-5.6-luna. gpt-5.6-sol and gpt-5.6-terra are in the catalog but now hidden in the
Codex list. gpt-6.3-astra stays outside the general catalog on purpose (only the
`video.recognize` queue uses it).

## Following a verified family in a queue

A subscription step can set `follow_latest: true` and keep an exact
subscription model as its fallback. `subscription_family()` recognizes Codex
Astra, Sol, Terra and Luna and Claude Opus, Sonnet, Haiku and Fable.
`queue_subscription_routes()` considers newer numeric versions of the same
family from `verified_subscription_ids()`. The selected model still has to
pass project policy, account access and the subscription billing gate before
dispatch. If no newer pin is allowed, the existing fallback remains the step.
A retired fallback pin still identifies the family. The route readiness check
uses the same resolver as dispatch, so it can report a newly confirmed pin
even when the original model is gone from the catalog.
A started attempt consumes that step's budget. The queue uses its next step
on failure, including quota exhaustion.

An explicit project grant such as `family:codex-sub/terra` or
`family:claude-sub/haiku` admits verified pins from that family on the
project's existing accounts. An exact model grant keeps its existing meaning.
Queue steps without the option and exact client requests retain their pins.
The worker and job reads apply the same project policy.

Account discovery and verification are distinct. A discovery process can use
the [catalog for the signed-in ChatGPT account](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)
where supported, or collect suggestions from the Codex App Server or the
Claude Code account picker. The [App Server catalog](https://developers.openai.com/siwc/token-sharing-open-source/codex-app-server)
can include bundled and cached models, so it cannot verify account entitlement
on its own. This release follows the existing verified registry. A future
worker lifecycle can add proofs from an authorized subscription-only canary
or an independently observed successful exact-model response on the same
account. It must reject rerouted, unconfirmed, or API-billed runs and keep the
previous verified model when no fresh proof is available.

The implementation exposes configured candidates through `subscription_models()`, exact
pin lookup in `subscription_model()`, and the availability check in
`subscription_model_verified()`. For a subscription job,
`prompt_for_messages()` preserves text turns and roles;
`subscription_messages()` converts image blocks of a vision-verified model into bounded
temporary attachments without placing base64 bytes in the CLI prompt;
`response_format_problem()` rejects unsupported formats before enqueue and
`output_problem()` validates the final JSON. `live_files()` hides expired
file bytes when the client polls the job.

Subscription jobs accept text role turns and `response_format` `json_object`
or `json_schema`; the final JSON is validated by the same check as the API path
(`json_object` must parse to an object, `json_schema` must match the schema;
schemas that cannot be evaluated are rejected at intake), and invalid output ends in an
`InvalidJSON` error. Tool declarations, tool history, nondefault temperature, max_tokens,
and `stream: true` are rejected before enqueue by default. The Codex App Server
client-tool path can be enabled separately with
`AGENT_SUBSCRIPTION_CODEX_TOOLS_ENABLED` and advertised per exact ID with
`AGENT_SUBSCRIPTION_CODEX_TOOLS_VERIFIED_MODELS`; see
[subscription tool loop](subscription-tool-loop.md). Claude has the same path
behind `AGENT_SUBSCRIPTION_CLAUDE_TOOLS_ENABLED` and
`AGENT_SUBSCRIPTION_CLAUDE_TOOLS_VERIFIED_MODELS`. OpenCode has no such list: its tools come with its runs switch (see [Tools of the client](opencode-login.md#tools-of-the-client)).
A Codex or Claude model with separately verified vision (2026-10-28 for Claude,
`VISION_PROVIDERS` in `providers/job_contract.py`) accepts up to five embedded, single-frame PNG,
JPEG, WebP, or GIF images, each at most 5 MiB,
10 MiB total, and 25 million pixels per image. Only `data:<type>;base64,...`
URLs are accepted; remote URLs are not fetched. The server fully decodes each
image, stores it as a temporary run attachment, passes the actual file through
Codex CLI `--image` or, for Claude, names it in the prompt and allows only the scoped
`Read(inputs/**)` tool to open it, and removes the workspace after the run. Live Claude canary
2026-10-28 (claude-opus-5-5, Broker's argv shape): a 64x64 red PNG in `inputs/` was opened with
Read (2 turns) and described as "red". An image requires
the existing `llm:vision` scope even when sent on a chat or other non-vision
capability; this change does not grant that scope to any project. A model-level
live input-vision canary is required before adding an ID to the vision list;
the authenticated Orchestra request is a further integration check.

`GET /v1/jobs/{id}` can return `files` for
worker-exported artifacts. Generated images must be decodable PNG bytes in
`content_b64` with a `.png` path and, for Codex export, sha256 and dimensions;
text or SVG is not an image result. File content expires under the worker's
normal artifact TTL. A direct Codex subscription worker run (`551063`)
generated and exported a decodable 1254x1254 PNG, 1,689,768 bytes, SHA-256
`9e8545d12421b78c41ca6a06b58d7f4d223eaeb053b2d5b32ee7b90e3ca56521`.
The universal HTTP route was also exercised by Orchestra: job `551214` produced
a decodable 1254x1254 PNG with SHA-256
`d19fae578ae4d4c0a03c3e5466ff197b4b3bde4c5a0447e44d1ab1e810e685a`.
This does not verify input vision or client tool-call conformance.

For the Orchestra adapter, submit the ordinary text request (no `tools`,
`response_format`, `stream`, nondefault `temperature`, or nondefault
`max_tokens`):

```json
{"messages":[{"role":"user","content":"$imagegen Generate exactly one real PNG image of a red apple on a white background. Use the built-in GPT image generation tool; do not draw it with code or SVG."}],"model":"codex-sub/gpt-6.1-sol"}
```

Use `POST /v1/jobs?capability=chat:fast`, then poll the returned `poll_url`.
On success, `status` is `done`, `provider` is `codex-sub`, `model` is the
catalog id, `model_served` is `null`, `billing_type` is
`subscription`, and `cost_usd` is null. A generated image is in `files` as
`path` ending in `.png`, `content_b64`, `size`, `sha256`, `width`, `height`,
and `expires_at`. Decode `content_b64` and check the PNG signature, SHA-256,
and dimensions; `text` alone is not an image result. After file expiry,
`content_b64` becomes null and `expired` becomes true. A run may complete
without an image, so the adapter must check `files` explicitly.

`/v1/agent/runs` remains available for diagnostics and features specific to
agent sessions. Clients of the universal jobs contract do not need it.

## GPT-6.2 subscription candidates

The default Codex catalog includes `gpt-6.2-astra` and `gpt-6.2-sol`, exposed as
`codex-sub/gpt-6.2-astra` and `codex-sub/gpt-6.2-sol`. These exact IDs appear in the
existing Codex account catalog; catalog presence alone does not prove a successful call.
They remain unverified by default. Before enabling either route, run an exact-ID
subscription check, then probe the exact ID from the owner console
(`POST /management/models/probe`). A passing probe marks the row verified and switches it on
(see [model-table.md](model-table.md)). Where the table has no subscription rows, the settings
path still applies: record the evidence in `AGENT_SUBSCRIPTION_TESTED_MODELS` and include the
successful ID in `AGENT_SUBSCRIPTION_VERIFIED_MODELS`. The evidence field is informational; the
verified state is the availability gate.

The worker Dockerfile pins [Codex CLI 0.171.0](https://github.com/openai/codex/releases/tag/rust-v0.171.0), the release that added both IDs to the bundled catalog. This dependency upgrade does not modify the existing verified-model, project/account, sandbox, or billing gates. Verify the running worker version and its intended ChatGPT account, then check the authenticated App Server `model/list` for the two exact IDs. Use the approved subscription-only agent diagnostic route for a short text request per ID; do not add a pin to `AGENT_SUBSCRIPTION_VERIFIED_MODELS` without a successful exact-ID result. An HTTP 503 with `subscription model availability is not verified` is returned before job creation by `/v1/jobs`; it does not show a provider or CLI failure.

Existing jobs API, project/account policy and subscription billing guards apply.
There is no API-billed fallback. `model_served` stays null unless independent CLI
response evidence identifies the served model; the requested ID alone is not proof.
Text verification does not establish vision, tool use or image generation support.
Client defaults, scopes and paid-continuation settings are unchanged.

Deployments with explicit environment catalog overrides must add the two candidates
there as well; changing source defaults alone does not change those deployments.
Documentation drafted by the Haiku subscription subagent, Broker job `623380`:
`model_served=claude-haiku-5-5`, account `claude-2`, billing `subscription` (2026-11-18).

## Subscription-first chat jobs (2026-11-26)

A chat job can be answered by a subscription model even though the client asked for a normal chat capability. This happens only for a project listed in `SUBSCRIPTION_PRIMARY` ([routing.md](routing.md#subscription-first-chat-lanes-2026-11-26)). The subscription run never gets a shell (`no_shell`), because third-party chat text must not drive one. Its limits are short: wall 180 s, idle 120 s, deadline 300 s from job creation. Before the handoff the account must also be able to serve: the billing gate is on, the login is not reported logged out, and no quota or account-down pause is running. If not, the job stays on the API walk at once.

If the subscription answers, the job finishes as a normal subscription job. If it fails (quota exhausted, 429, CLI or worker error, invalid JSON, timeout), the same job id goes back to the project's normal API walk. Subscription-first runs never wait for a quota reset; they fall back at once. The client-facing contract is in [api.md](api.md#subscription-first-projects-2026-11-26). When a failed run goes back to the API walk, `revert_to_api` removes `model_observations` and `observations_truncated` from the job's `result_meta` (other keys, including `route`, stay), so the next leg cannot be reported under the failed attempt's model.

From 2026-12-18 a listed lane may name an ordered `"models"` list (codex-sub and/or claude-sub). `choose` (`services/subscription_chain.py`) takes the first model that is routed on and verified, allowed by the project and agent policy, whose account can serve now and whose lane share has room; a model that already failed (`subscription_tried_models`) is skipped, so a failed Codex run goes to Claude before the API walk. chat:batch also has a lane-wide list, `CHAT_BATCH_SUBSCRIPTION_MODELS`, and may wait for a free lane share before the API walk. See [routing.md](routing.md#subscription-first-chat-lanes-2026-11-26).

### Vera nightly analyst

`GET /v1/queues/agent.office.nightly/readiness?require_subscription=true` reports configuration
readiness for version 2 without reserving a slot or starting inference. Both `llm:chat` and
`llm:agent` are required. Readiness needs at least one configured subscription and does not
promise current quota or capacity.

Submit with `POST /v1/jobs?queue=agent.office.nightly`, `workflow=office.nightly`,
`labels.agent=nightly-analyst` and text messages. Omit model, key tier and tools. The
built-in chat:smart route is fixed to `opencode-sub/glm-5.4`, then
`codex-sub/gpt-6.2-astra`, then `claude-sub/claude-opus-5-5`, with up to 160 s per leg and
480 s total from job creation. The OpenCode leg has no paid-continuation switch. It is closed
when OpenCode runs are off (`AGENT_OPENCODE_RUNS_ENABLED`) or the model is not in the
subscription's list; then the queue goes on to Astra. When all three OpenCode places are busy
or the account is paused, the queue also goes on to the next leg.
Only Vera's already allowed owner account can run these exact models through this queue.
The queue-specific authorization does not grant direct model pins or extend any other route.
The worker rechecks the subscription and paid-continuation guard before launch. A skipped or
failed final leg ends the job without a key-based API walk, including on the last retry.
Use the normal job poll route for the outcome and route evidence.
The project needs `llm:agent` and `llm:chat`, at admission and again when the worker starts the run.
The `nightly_allowed` check ties `NIGHTLY_QUEUE` to `NIGHTLY_PROJECT` and the three
`NIGHTLY_MODELS` of the immutable `NIGHTLY` version. For the Codex and Claude legs, disabling
the account's paid continuation verification makes the corresponding leg ineligible.
