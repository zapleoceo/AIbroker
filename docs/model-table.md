# Model table (migration 042)

## Gemini routing audit, 2026-12-28

The code defaults for text and vision now request `gemini-3.5-flash-lite` explicitly.
Google has redirected `gemini-2.5-flash` to that model since December 1, 2026; keeping
the old id made the chosen model differ from execution. The ASR transport's chat
fallback uses the same explicit replacement. Remaining rotation models keep their
relative order, and the primary is not retried as a rotation sibling.
`gemini-2.5-flash` is no longer seeded or offered by the code catalog. Historical
usage is unchanged. Existing owner-managed model rows still require operator review
and explicit disabling; a release never overwrites the owner's model edits.
The retired `gemini-4-argon` redirect is also removed from the code catalog;
existing Carbon pins use the current Standard prices ($4 input, $20 output,
$0.20 cache read per million tokens). No automatic Argon-to-Carbon pin is added.

`gemini-2.5-flash-lite` remains the utility default and billing probe: Google still
supports it for eligible existing accounts. Speech, live, image, embedding and
subscription routes are unchanged. This is a targeted correction, not completion
of a full provider catalog review. See the [provider defaults](providers.md) and
[Gemini model specs](../src/aibroker/providers/provider_specs/gemini.py).

Official sources: [deprecations](https://aistudio.google.com/docs/deprecations),
[replacement capabilities and pricing](https://aistudio.google.com/docs/models/gemini-3.5-flash-lite).

The list of models and of OpenAI-compatible providers the broker serves is kept in the database:
`broker_models` (one row per routing id) and `broker_providers` (one row per added provider
address). The owner changes it in the console (`/management/models`, see below). A change needs no
release: every process picks it up within 10 seconds.

The list in the code is still the seed and the fallback. No row holds a credential. A provider row
only points at an existing `api_keys` row (`key_id`).

Code: `providers/model_table.py` (lays the table over the registry), `services/model_refresh.py`
(reads and seeds the table), `services/model_admin.py` (console operations),
`routes/management_models.py` (HTTP), `agent/model_probe.py` (probe of subscription models),
`db/model_models.py` (the two ORM rows).

## Seed, refresh and fallback

- **Seed.** Each api process seeds the table when it starts, under a Postgres advisory lock so the
  two web workers do not seed together. A model of the list in the code that is missing from the
  table is added. A row the owner never edited (`source = code`) is set to the code's values, so a
  release updates it. A code row the owner never touched, never probed, and that the code no longer
  lists, is deleted. A row the owner added or edited (`source = owner`) is never overwritten.
- **Refresh.** Every process re-reads the table every 10 seconds (`REFRESH_S`) and rebuilds its
  in-memory registry from it. A console change refreshes the process that handled it at once. The
  subscription workers only read.
- **Fallback.** With an empty or missing table the broker serves the list in the code. A failed read
  keeps the last state the process applied; before any read succeeded, that is the list in the code.
  Each distinct error type is logged once as a warning.

## Switching a model off

A `PATCH` with `enabled: false` takes the model out of what the process serves:

- **Default lane.** If the model was the default of a lane, the next model of that lane's rotation
  becomes the default. If none is left, the lane has no default.
- **Queues.** A queue step that names a switched-off model is left out when the queue is read. A
  `follow_latest` subscription step is kept. `video.recognize` has its own verified model, so its step
  is left out only when the owner switched that model off, not while its general probe is pending or failed. If every step would be left out, the queue is
  refused as invalid, with the reason of each step.
- **Pins.** A request that pins the model gets HTTP 400 with the reason, for example
  `model 'x' is switched off: switched off by the owner`. An embedding or decision call for a
  switched-off default is refused the same way.
- **Reason.** A model that is off because its probe failed or has not run yet reports
  `its probe failed: <reason>` or `it has not passed a probe yet`.

## Prices

Prices are in USD per million tokens (input, output, optional cache read). Audio and speech models
keep the per-minute or per-character price of the code.

- **Known.** The code's price for a code model; LiteLLM's price (`pricing: litellm`) for a new model
  whose id LiteLLM knows; or the owner's own price (`pricing: override`).
- **Free.** An owner price of 0 and 0 (`pricing: free`). It counts as known.
- **Unknown.** A new model that LiteLLM does not know and that has no owner price (`pricing: unknown`).
  It is shown as `kind: unknown`, `known: false`. While `REFUSE_UNPRICED_PAID_CALLS` is on (the
  default), a paid key is not used for it, and a probe uses only keys that are not paid. An OpenRouter model
  without the `:free` suffix is treated as paid on a free key too.
- **Subscription.** A subscription model has no per-token price (`pricing: subscription`); a price
  is refused with 422.
- **Code models.** A price can be set only where the code's model is a plain per-token LiteLLM
  model (422 otherwise). `price: null` restores the code's price.

## Probes

- **New model.** It is added switched off and not verified, then probed with one short real call:
  text (`Reply with exactly OK.`, 64 output tokens, 40 s timeout) or one embedding. A pass sets
  `probe.status` to `ok`, marks the model verified and switches it on. A failure sets `failed`, keeps
  it off and stores the reason (the key is redacted).
- **A model that already worked** keeps its switch when a later probe fails; only the reason changes.
- **Keys.** Up to three keys are tried, free ones first. Another key is tried only when the failure
  was that key's own (authentication or rate limit). Each probe call is written to the usage log
  (`capability = probe`, `workflow = model-probe`).
- **Subscription models.** The api cannot run the vendor CLI, so the row becomes `queued`. The
  worker of that subscription claims one queued model, asks the exact model for one word on its own
  login, and writes `ok` or `failed`. Without a proven login the worker sends nothing. A claim left
  `running` for over 5 minutes is taken again. An answer from another model fails the probe.
- **Switching on** a model that has not passed a probe is refused with 409.
- **Changing a provider's address or key** switches its models off and unverifies them, with status
  `never` and the reason `the provider was changed: probe again`.
- Only text and embedding models can be probed (422 otherwise).

## Console API

Base path `/management/models`. Auth: the `X-Console-Key` header (exactly one value) with the scope
`providers:manage`. Responses are `Cache-Control: no-store`, and no credential is returned. Missing
or wrong key: 401. Scope missing: 403. Management not configured: 503.

| Method and path | Body | Success answer |
|---|---|---|
| `GET /management/models` | none | 200: `{"models": [...], "providers": [...]}` |
| `POST /management/models` | `ModelIn` | 201: the model view, after its probe |
| `PATCH /management/models` | `ModelPatch` | 200: the model view |
| `POST /management/models/probe` | `{"id": "..."}` | 200: the model view (`queued` for a subscription model) |
| `PUT /management/models/providers/{name}` | `{"base_url": "...", "key_id": 1}` | 200: the provider view |

- **`ModelIn`**: `provider` (required); `model` (3 to 160 characters, the name as the provider
  writes it; the routing prefix is added. If the provider's own model name starts with the same
  prefix (for example Groq's `groq/compound`), send the full routing id `groq/groq/compound`,
  because one leading prefix is removed.); optional `price` (`input_usd_per_mtok`,
  `output_usd_per_mtok`, `cache_read_usd_per_mtok`, each 0 to 100000); `abilities` (`text` true by
  default, `vision`, `tools`, `embeddings`, `context_tokens`; vision needs text, and text or
  embeddings must be ticked); `note` (max 500). Unknown fields are refused.
- **`ModelPatch`**: `id` (required) and at least one of `enabled`, `price`, `abilities`. An edit of
  `price` or `abilities` makes the row `source = owner`.
- **Model view**: `id`, `provider`, `source` (`code`, `owner`, `catalog`, or `account` for a model that a
  subscription account offers and the table does not have; probing it creates the row), `enabled`,
  `usable` (enabled and verified), `offered` (whether a signed-in subscription account offers it now;
  null when unknown and for API models, see
  [subscription-models.md](subscription-models.md#what-a-chooser-sees)), `price` (`kind`, `known`, the rates), `abilities` (`text`, `vision`, `tools`,
  `embeddings`, `context_tokens`), `capabilities`, `can_probe`, `probe` (`status`, `reason`, `at`),
  `note`.
- **Provider view**: `name`, `kind` (`builtin`, `subscription` or `openai_compatible`), `base_url`,
  `key_id`.
- **Errors**: 404 unknown model id; 409 model already in the list, switching on an unverified model,
  or a built-in provider name; 403 for the hub key when a provider address or key is refused (see
  "Adding an OpenAI-compatible provider"); 422 invalid field or rule (also an invalid provider name in the path).

## Adding an OpenAI-compatible provider

`PUT /management/models/providers/{name}` with a `base_url` and an optional `key_id`, the id of a
key already saved in the broker. The `base_url` must be `https`, name a public host, use port 443 or
8443 only, and carry no login, query or fragment; IP addresses and internal names are refused.

**Warning: the referenced key is sent to that address.** Each call of the provider goes there in the
OpenAI format, with the key. Use only an address you trust. Without `key_id`, the provider uses the
keys saved under its name. Built-in names, including `openai_like`, `vivix`, `claude-sub` and
`codex-sub`, are refused with 409. Models are then added with `POST`, using the provider name. `opencode-sub` models are not added or probed by hand: they come from the subscription's own list ([opencode-login.md](opencode-login.md#models)).

**The hub key has stricter rules here.** The owner console is not restricted. With the hub key only:

- A `key_id` of a key saved for another provider gives `403`.
- A change of address gives `403` while the provider has a lent `key_id`, or any key saved under its
  name (even a switched-off one). A new provider with a saved key under its name is refused the same way.
- The hub may still switch `key_id` to another key saved for this provider when the address stays the same.

Only the owner changes a provider's address in the console.

## Migration and rollout

1. Apply `infra/sql/migrations/042_broker_models.sql`. It is additive and idempotent (two new tables).
   The header of the file gives the command:
   `docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker < /var/www/aibroker/infra/sql/migrations/042_broker_models.sql`.
   The code works in either order: until the tables exist, the list in the code is served.
2. Deploy the code. The first api start seeds the table.
3. Re-run `infra/agent-db-role/role.sql` only if the worker role itself needs setting up again. The
   migration already grants `aibroker_agent` what the subscription workers need (`SELECT` on both
   tables, and `UPDATE` on the probe columns of `broker_models`) when that role exists.

**Verify in production**: `SELECT count(*) FROM broker_models;` equals the number of models in the
list in the code, subscription candidates included. `GET /management/models` lists them with
`source: code`. The api log has no line `model table cannot be read`. Probe only a model whose price
is known, because a probe is a real paid call.

**Rollback**: deploy the previous code. It does not read either table, so the tables can stay.

## Example queue

A route queue (see `routing.md`) with four steps:

1. Claude Sonnet: `claude-sub/claude-sonnet-5-5` (subscription)
2. GPT Sol: `codex-sub/gpt-6.2-sol` (subscription)
3. Gemini, `tier: free` (free keys only)
4. Gemini, `tier: paid` (paid keys only)

When the owner switches GPT Sol off, its step is left out when the queue is read, and the walk is
Claude Sonnet, then free Gemini, then paid Gemini. A paid Gemini model with an unknown price is not
used on a paid key until the owner enters its price.

## Code map

- `providers/model_table.py`: `ModelRow` (one row as the code sees it), `CompatibleProvider` (an
  added provider), `OpenAICompatibleAdapter` (sends a provider's calls to its address), `apply` (rebuilds
  the registry from the rows), `reset` (back to the list in the code), `seed_rows` (the code's list as
  rows), `spec_for` (row to `ModelSpec`), `code_model` and `code_provider` (the code's own entries),
  `subscription_table` (subscription models from the table), `is_compatible_provider`, `key_slot` (the
  key an added provider borrows).
- `services/model_refresh.py`: `refresh` (read, seed, apply), `refresh_quietly` (keeps the last state
  on error), `refresh_loop` (every 10 seconds), `as_model_row` (ORM row to `ModelRow`), `reset`.
- `services/model_admin.py`: `list_models`, `model_view`, `add_model`, `edit_model`, `probe_model`,
  `save_provider`; the request models `ModelIn`, `ModelPatch`, `PriceIn`, `AbilitiesIn`, `ProbeIn`,
  `ProviderIn`.
- `routes/management_models.py`: `console_models`, `console_model_add`, `console_model_edit`,
  `console_model_probe`, `console_model_provider_save`.
- `agent/model_probe.py`: `probe_requested_model` (the worker's one probe of a queued subscription model).
- `db/model_models.py`: `BrokerModelRow`, `BrokerProviderRow`.
- `providers/registry.py`: `disabled_reason` (why a model is off), `refuses_tools`, `exceeds_context`.
- `providers/cost.py`: `owner_price_cost` (billing at the owner's price).
- `providers/subscriptions.py`: `configured_catalog` (the settings alone, the seed of the subscription rows).

## Nightly catalog receipt

Migration 045 adds the catalog source to the model table. Apply it before enabling discovery.
The monitor checks the configured local hour on its existing sweep (every ten minutes by default).
Set `CATALOG_REFRESH_HOUR_ICT` to an integer from 0 to 23 in both API and monitor deployments.
An empty value disables scheduled runs. Confirm the active timetable with the operator before
selecting 3 (20:00 UTC on the preceding day). The first sweep at or after the configured hour
runs for that ICT date. A PostgreSQL transaction lock coordinates manual and scheduled runs.
The model changes and audit receipt commit together.

Management clients with `providers:manage` can POST `/management/models/refresh` for a manual
run and GET the same URL for the configured hour, current PostgreSQL run lock, last receipt,
its rollback (when requested) and the last completed run without a source warning (either `ok` or `partial`).
A replay returns the day's existing completed receipt. Broker audit action `catalog.nightly`
contains the source, UTC timestamp, added and disabled IDs, per-provider catalog fingerprints,
current queue versions and available subscription listing timestamps. The catalog fingerprint
covers stored routing facts. The queue versions identify the database configurations in use.

OpenRouter's public list supplies dated retirement, text modalities, context and pricing.
A new free text endpoint is available for explicit selection when every active and live key scoped for
that lane is free-tier and confirms the same free endpoint through OpenRouter's official
account-filtered list. Otherwise it enters the table disabled for management review. A missing ID alone does not establish retirement. A catalog-managed model
explicitly expired or no longer meeting free-text criteria loses verification. Owner-managed
rows retain their settings. A malformed or unavailable source produces a warning and another
attempt on a later sweep. Other connected API providers are recorded as unverified. Subscription
snapshots come from existing account workers and carry their own observation dates. These cases
produce a partial receipt. Routing chain edits still use the versioned queue management workflow.

To stop scheduling, clear the hour and recreate the monitor and API with the updated environment.
Keep the audit rows and migration during code rollback. Review affected IDs in the receipt through
model management before enabling any previously disabled endpoint.

The monitor also reads per-key model listings for OpenAI, Groq, DeepSeek, Mistral, Cerebras,
SambaNova, NVIDIA, Z.AI, Anthropic, Gemini, Cohere and ElevenLabs at fixed provider URLs. The receipt records the intersection of the listings of active and live keys and its observation time. A key that the monitor has marked dead is skipped.
A failed or incomplete read keeps the last confirmation and triggers a retry. Model IDs alone
supply insufficient price and compatibility evidence for activating a new route.

To withdraw new automatic activations from the latest receipt, POST
`/management/models/refresh/{catalog_version}/rollback` with the version returned by the status
endpoint. Repeat requests return the original rollback receipt. A stale version returns 409.
The broker disables the affected catalog-managed pins, retains history and records
`catalog.rollback` in the audit journal. Owner-managed and subsequently probed models are skipped.

For Cloudflare the monitor reads the Workers AI catalog for the account bound to each key.
That listing has no page count, so pages are read until an empty one.
For HeyGen, Vivix and Voyage it checks the published documentation and records its SHA-256
fingerprint. A document change needs review before applying model facts. A custom provider
without an official catalog binding appears in `missing_catalog_sources`.

An empty OpenRouter account listing or a listing missing a previously verified catalog pin
that is still publicly compatible produces a warning. The OpenRouter update is atomic across
scoped keys. A paid key prevents new automatic activations and preserves existing confirmations.
Explicit public withdrawal removes verification. Confirmation by the public catalog and every
eligible free key restores it, while preserving the owner's enable switch. The receipt lists
restored IDs separately. A scheduled slot allows three attempts in total, at least ten minutes
apart. Further sweeps reuse the receipt until the next night. Manual retry remains available.
