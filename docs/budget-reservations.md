# Shared durable budget reservations (local implementation)

Migration 030 adds `BudgetLedgerLock` and `BudgetReservationRow`. Positive ordinary
estimates get a UUID, project/key binding, amount (rounded up to eight decimals),
original UTC day/month, debited-window flags and state `held`. `Attempt.reservation_id`
passes that identity to booking/refund; equal amounts on one key are never matched
by amount. A zero estimate creates no reservation, but paid/trial calls still
check every key/project/global limit against settled spend and unresolved holds.
The explicit free-tier zero-estimate bypass remains. `known_free_model` exempts
the special paid cap-0 refusal only; it does not bypass an already exceeded cap.
Unknown provider prices are not inferred from this accounting mechanism.
For a `paid` key, a call on a model with no known price is refused before this path
(`UnpricedModelError`, `REFUSE_UNPRICED_PAID_CALLS`; see [pricing.md](pricing.md)), so
it reserves nothing.

`admit_ordinary` acquires `lock_budget`, reloads the key, checks daily/monthly key
and project limits and the global daily limit, then inserts the hold and updates
key counters in one transaction. Project limits honor the stricter of fresh DB
and caller caps. `ordinary_held` sums all unresolved ordinary holds regardless of
age; the existing Vivix hold rows remain their authoritative source. Both paths
sum settled usage plus both kinds of holds under the same lock. Global admission
uses live usage, not the former 30-second cache. No network operation holds a DB lock.

Lock order is shared budget lock, then Vivix ledger lock (Vivix only), then key.
Vivix monetary transitions also take the shared lock. Its local lifetime limits,
CAS lifecycle and ambiguous-submit retention remain unchanged. `get_runtime`
still returns None, so the public Vivix route remains disabled/503.

`record_usage(reservation_id=...)` takes the shared lock, validates the exact
key/project binding and calls `booking_reservation`. In the SAME transaction it
refunds the estimate, inserts usage, books actual counters, and marks the hold
settled with usage ID and a fingerprint of the booking parameters. Exact retries
return that ID without another charge; changed parameters fail. A failed write
rolls back the refund and leaves the hold. This also covers billed quality
rejections. `_shield_booking` keeps a strong task reference so cancelling its
caller does not interrupt the transaction. Unreserved usage writes also acquire
the lock, though no reservation can bound a call that supplied no estimate.

`release_cost(reservation_id=...)` is an idempotent cancellation refund. Missing
IDs cannot touch holds; settled/released IDs do nothing, and booking a released
ID is rejected. `refund_debit` subtracts only from the original stamped windows.
`uncounted_key_holds` adds holds omitted by a reset without double-counting those
already in current key counters. `budget_day` supplies the UTC admission date
after acquiring the budget and key locks. Booking samples `budget_now` after
the budget lock and binds the same UTC timestamp/date/month to usage and counters.
It does not use PostgreSQL transaction-start `CURRENT_DATE`/`now()` for money
windows, because a lock wait can cross midnight or the start of a month.
Ordinary answered failures still book zero, as before (a timed-out paid image call is the exception, see below), except a Gemini image or speech
reply answered with `usageMetadata` but no usable result, which books the tokens Google
counted (see [api.md](api.md)); ordinary cancellation refunds. This preserves existing invoice-reconciliation policy for answerless
timeouts. Vivix ambiguous submissions instead retain their hold until verified
reconciliation, and never retry POST automatically.
A failed attempt's settlement row (`$0`, or the billed usage of an answered Gemini image or speech
reply with no result) is written even if penalizing the key raises or the
call is cancelled. If that row cannot be written, the hold is released instead, unless the row
carries billed usage: then the hold is kept. The Gemini image and speech transports attach the reported usage to the error with `with_billed_usage`, and `services/attempt.py` reads it with `billed_usage_of` (both in `providers/provider_errors.py`). Only a
full database outage can still leave such a hold, with no automatic expiry.

An image call that times out with a possible charge (`ImagePaidTimeout`, `services/image_unknown.py`) is the exception: its usage row books $0 but does not settle the hold. The reservation stays `held`, tied to the job by a `media_dispatch` row in phase `unknown`, and counts against the key, project (daily and monthly) and global caps until an operator resolves it: released after confirmation of zero cost, or settled at the confirmed USD amount on the day of resolution. A held hold never expires, and it outlives the job row: the nightly retention script can delete the job (see deploy-ops.md, Retention), but the receipt and the hold survive and resolve without it.

Queued speech (`/v1/speech/jobs`): after the send fence, a direct Google HTTP
refusal of the generate call (400, 401, 402, 403, 404, 413, 422 or 429) books $0 and settles
the hold, because Google bills no tokens for a 4xx. Every other failure after the send fence
keeps its hold. See [api.md](api.md).

Video (queued `/v1/video/jobs`): a Gemini create answered directly with HTTP 400, 401, 402,
403, 404, 413, 422 or 429 is documented as unbilled and books $0. Any other create failure
(5xx, 408, 409, 499, timeout, broken connection) keeps the hold. Any error after an accepted
create keeps the hold, and the job is reconciled by GET only. HeyGen keeps the hold after
every error following its create, since no status is documented as unbilled. Vivix
ambiguous submissions are unchanged. See [api.md](api.md) and [heygen-video.md](heygen-video.md).

Operational limits and review gates:

- Migration 030 is prepared only. Drain old workers/in-flight requests before
  any future deployment: old reservations have no durable identity and cannot
  be safely synthesized. Apply 028/029/030 before code that reads these tables.
  No rolling mix of old/new accounting implementations is supported.
- No hold expiry or automatic crash refund. Process death and failed booking
  leave durable obligations for explicit reconciliation. There is no new public
  reconciliation API or operator UI in this change (later: the dashboard page
  `/dashboard/holds` is the operator UI for unknown-outcome holds, see
  [Unknown-outcome holds](#unknown-outcome-holds)). Do not purge held rows or
  settled idempotency records as ordinary job/usage retention.
- The singleton serializes budget mutations across projects. PostgreSQL load,
  contention and concurrency validation remain required before release; local
  SQLite transactions are not evidence of PostgreSQL behavior.
- Estimates are admission limits, not guaranteed upstream charges. Actual
  settlement above the estimate records the debt honestly. Unestimated calls,
  existing zero-cost policy and external invoice reconciliation remain limits.
- Haiku documentation review is unavailable/unmet. This document is a manual
  implementation draft. Publication denial and disabled-provider gates remain.

Validation: `test_budget_reservations` covers both admission orders and concurrent
admission on different keys, daily/monthly/global limits, equal amounts across
projects, repeated finalize/refund and rollover. `test_budget_attempt_atomic`
exercises the post-response booking gap, billed rejection, cancellation of the
shield caller, atomic rollback, transaction overlap, and error/cancel cleanup.
The former three strict XFAIL cases in `test_vivix_budget_overlap` now assert
rejection and PASS. PostgreSQL migration tests isolate schema from create_all,
apply 028→029→030 and repeat migrations while preserving unresolved holds;
they remain NOT RUN locally without an authorized TEST_DATABASE_URL.

`test_budget_zero_clock` covers zero-estimate paid/trial/known-free calls against
exceeded key daily/monthly, project daily/monthly and global caps, with settled
spend, ordinary holds and Vivix holds. It verifies exact-cap acceptance without
inserting a zero hold, the free-tier bypass, and controlled post-lock month
rollover for admission and atomic usage booking.

## CI compatibility correction and rollout preparation (2026-11-17)

CI run 44151895130 on fba9e62 found ten outdated collaborator assertions in
test_reservation_release and test_review_2026_09_07, on both SQLite and PG shard3.
The local correction returns explicit reservation IDs from mocks, distinguishes
zero-cost settlement from cancellation refund, and asserts the ID and exact cost
passed to booking. Success must not release before booking. Runtime code, gates,
limits and error policy are unchanged. These corrected tests have NOT been run
locally, respecting the owner's request; static lint is not execution evidence.

The same original PG shard ran test_vivix_postgres (three tests) successfully,
but the full run failed/cancelled other shards: the PostgreSQL gate is NOT PASS.
This note is not Haiku evidence. Local native/npm Claude executables were not
found; the documented server agent-worker CLI is not proof of a usable Haiku
documentation executor in this session.

### Required maintenance sequence before any merge-triggered deployment

1. Close CI/quality and Haiku documentation gates for the reviewed revision.
   Confirm production SHA/schema and aggregate in-flight/hold state read-only.
2. Establish an approved maintenance window that stops new admissions, then drain
   existing requests and stop all old API/dispatcher/accounting writers. Capture
   which agent workers were running; preserve workers intentionally stopped by
   the owner. Do not equate an eight-second shutdown grace with a completed drain.
3. Confirm a recoverable backup owned by the existing Vera/NAS procedure, with
   exact snapshot/time and restoration evidence. No backup was made by this task.
4. With writers stopped, apply reviewed 028,029,030,031 in order, stopping on any
   SQL error. Review legacy video quarantine from031 and unresolved legacy holds;
   never synthesize missing reservation IDs or infer refunds.
5. Only after that evidence permit the reviewed merge. The existing restricted
   script fetches/reset-to-master, builds, starts base services and refreshes only
   agent workers it observes as running. It does NOT back up, drain or migrate.
   Pre-stopped agent workers therefore need an explicit approved restart list;
   do not blindly start every profile. Verify exact image/SHA, schema, readiness
   and financial invariants without model generation before reopening admissions.
6. On failure keep admissions stopped and preserve ledger/receipt rows. Do not
   roll back to pre-ledger binaries or restore a stale DB over new financial
   events without a reconciled recovery plan. No destructive down migration is
   supplied. Vivix activation remains disabled throughout.

Operational gap: the ordinary autodeploy cannot guarantee steps2-4 itself. They
need a separately approved maintenance execution with evidence before merge, or
a reviewed deploy-orchestration change. This local preparation changes neither
the production script nor CI and does not authorize production actions.

## Holds of a disabled project's queued job

A queued job of a deactivated or deleted project is stopped by the gate (`is_disabled` in
`services/project_gate.py`: the project is gone, or its `is_active` is known to be false; a NULL flag is not
a refusal). Its holds depend on whether a call was sent (see [api.md](api.md)):

- Gate trips before anything was sent: the job ends `project_disabled`, a prepared speech hold is released,
  and a prepared, never submitted Vivix ledger hold is released by `release_unsent` (`services/vivix_jobs.py`).
- A call already sent is never reported as `project_disabled`. Its answer is delivered and booked as usual.
  A failed sent call on the non-fenced lanes (and a job whose worker died mid-run) ends
  `sent_call_not_retried`, is not requeued, and keeps its request unit; its hold and usage follow the ordinary
  failed-attempt rule.
- A sent speech call ends `speech_outcome_unknown`; its hold can be charged or refunded by hand on `/dashboard/holds` (see [Unknown-outcome holds](#unknown-outcome-holds)). A sent video generation keeps its existing reconciliation
  state: with no receipt the media outcome is unknown; with a known receipt it is `reconciliation_required`,
  resumable by an admin after the project is re-enabled. A sent Vivix job ends with the error
  `VIVIX_UNRESOLVED` ("Vivix submission requires reconciliation") and its hold kept.
- A call resolved while the project was still active and then requeued ends `project_disabled`; its booking stays.

A call already in flight at a provider is not interrupted by the deactivation. `queued_job()` yields a
`QueuedJob` for the attempts of a claimed job, `note_call_sent()` marks it when a call leaves, and
`check_queued_attempt` (called by `run_attempt`) raises `ProjectDisabled` before the hold of a queued
attempt whose project is off. Request-cap units are returned by `return_request` (`services/request_cap.py`)
only for jobs that never reached a provider.

## Conservative pre-call holds

`CONSERVATIVE_RESERVATIONS` (default `true`; `false` restores the earlier holds)
changes only the pre-call hold, the reservation taken before a call runs. Booked
cost, prices, cap values, routing size filtering and size-ceiling learning are
unchanged.

- Audio transcription: `estimate_transcription_cost` sizes the held audio at
  16 kbps instead of 32 kbps, so held seconds double. The booked-cost duration
  fallback still assumes 32 kbps.
- Chat: `reservation_prompt_tokens` counts ASCII at 4 chars/token, other Latin,
  Greek and Cyrillic text (below U+0530) at 2 chars/token, and wider scripts
  (CJK, Hangul, Thai, emoji, ...) at 1 char/token. The per-text count is
  `conservative_text_tokens` (providers/context_limits.py). The hold is never below the
  routing estimate, and tool declarations are included. Routing and size
  learning keep `estimate_prompt_tokens`.
- Live: `estimate_live_cost` adds the system instruction and tool declarations as
  text input, counted once per 10 s of the session ceiling.

Embeddings, decisions, TTS, image and video holds still use 4 chars/token.

Measured effect on the hold (booked cost is not affected):

- Short Russian chat: +1-3% (output tokens dominate the hold).
- 20k-char Russian prompt: +28-52%; 20k-char CJK prompt: +100-188%.
- One-minute voice file: the hold doubles (whisper-1 $0.006 to $0.012).
- 25 MB upload: whisper-1 $0.66 to $1.31; gemini-3.5-transcribe $0.55 to $1.09.
- Live, 540 s session with 3 tools: a 2k-char Russian system instruction $0.214
  to $0.263 (+23%); 8k chars $0.385 (+80%); a 60k-char Russian system
  instruction (the maximum) $1.43 (was $0.21).

Consequence: with daily or key caps of about $1, a large upload or a Live call
with a very long prompt can now be refused before the call, where it previously
passed the cap check.

These holds are still not strict upper bounds. Audio below 16 kbps (such as AMR
or very low-bitrate Opus), very unusual text, and Live history re-billing can
still exceed them.

## Unknown-outcome holds

Dashboard page `/dashboard/holds` (see [dashboard.md](dashboard.md)). Code:
`services/unknown_holds.py` (list, ageing), `services/unknown_hold_references.py` (reconcile
path or "undetermined" for a referenced hold), `services/unknown_hold_confirmation.py` (input
rules, audit row), `services/unknown_hold_actions.py` (charge, refund),
`routes/dashboard_holds.py`, `web/templates/holds.html`. Apply migration 036 before enabling settlement.
Nothing on this page calls a provider, and nothing is charged or refunded
automatically. Every action is an operator click.

### What is listed

`list_holds()`, oldest first:

- Media (image, video, speech): a `media_dispatch` row in phase `unknown` or `submitted`,
  whose reservation is `held`, and whose job row is absent or not `pending`/`running`.
  Kind is the job's capability, else the receipt model's capability, else `unknown`.
  A `submitted` receipt is listed whether or not the provider returned an id; with an
  id, neither action is allowed (see below).
- Vivix: a ledger row with a key and `reserved_usd > 0`, state `unknown` or `submitting`,
  and no `pending`/`running` job. Ref is `vivix-<job id>`.

### Ageing

`AGE_AFTER` = 72 h. A hold is aged when `now - since >= 72 h`:

- Media: `since` is the receipt's `claim` time. If the claim falls on a later day than
  the admission day, the admission day's midnight is used instead.
- Vivix: the job's `started_at`, else `created_at`. A Vivix hold whose job row is gone
  has no `since` and counts as aged at once.

Ageing is derived when the list is read. Nothing is stored on the hold, and the state stays
`held`, so admission is unchanged. An aged hold reads "estimate / not reconciled" on the
page, and the overview attention item turns `bad` (see [dashboard.md](dashboard.md)). It is
not booked as spend, and there is no automatic refund or charge and no provider billing
lookup. The label is the only effect of age: at 72 h nothing about what may be done with the
hold changes. A hold with a provider reference stays blocked at any age.

The transition is logged once per hold by the monitor. `mark_aged()` runs on every monitor
pass (`MONITOR_INTERVAL_S`, default 600 s) and checks the audit log for an existing
`hold.estimate_unreconciled` row with that hold ref. For each new one it writes a log
warning and an audit row (actor `monitor`, target = hold ref, metadata `project_id`,
`job_id`, `kind`, `amount_usd`). A failure in this check does not stop the other monitor
checks.

### What an open hold counts against

A held hold keeps the UTC day and month it was admitted on (`day`, `month`,
`debit_daily`, `debit_monthly`), but that stamp does not limit where it counts. Until it is
closed, it counts against every current day's and month's key, project and global limit.
`ordinary_held` sums all held rows regardless of date. `uncounted_key_holds` adds only the
rows the key's current window counter does not already include: a row is skipped when its
debit flag is set, the key's reset date equals the current window and the row's stamp equals
it. Every other held row is added.

- Charge books the usage row on the day of the charge (the charge's day and month), not
  the call's day.
- Refund subtracts from a key counter only while that counter is still the hold's own
  window (`refund_debit`). A window already reset by then is left alone.

### Operator input

`confirm` (`services/unknown_hold_confirmation.py`) validates every input server-side,
before the hold is looked up:

- Operator: a session with a user id. An `X-Admin-Key` session is refused on these POSTs.
- Currency: `USD` only, chosen explicitly.
- Amount: a plain decimal, at most 9 integer and 8 fractional digits. Charge: above 0.
  Refund: exactly 0 (the provider charged nothing).
- Reference: the reconciliation number (invoice, ticket or line), matched by `_REFERENCE` in
  `unknown_hold_confirmation.py`: 3 to 40 characters, at least one digit, no spaces, no more
  than 8 letters in a row. Separators are `- _ . / #`; only the leading part may be letters
  only, and every later part needs a digit. So it cannot carry prose from a letter or invoice.
  The stored target is lower-cased.

One reference closes one hold. `check_reference_free` checks a normalized key
before processing. In the same transaction as settlement, `record` claims the
unique `HoldReferenceKey` with an insert that must return one row. A collision
rolls back the transaction, including any usage or refund. A replay after a
lost acknowledgement is recognized by the usage row already written.

Apply migration `036_hold_reference_keys.sql` before deploying this change.
It backfills any retained confirmation targets and can run twice. A key is
the SHA-256 digest of the trimmed, lower-case ASCII reference. It contains no
operator, amount, invoice text or job id. It survives normal audit retention.
Preserve the table across rollbacks. Previously purged references cannot be
recovered from the audit. An invoice covering multiple calls needs distinct
line references.

**Upgrade boundary.** The old `media.resolve_no_submission` and
`media.resolve_billed` events used free-form evidence and a job id as target.
Neither field is a canonical reference. Migration 036 only imports structured
`hold.charge` and `hold.refund` targets. Before enabling settlement, the operator
must identify any historical reconciliation numbers that remain eligible for
reuse and reserve their normalized digests. Never derive them by parsing
free text or copying a job id. If a number cannot be established, keep
settlement disabled until the operator defines the eligible period.
The read-only dashboard has no migration prerequisite.

Both admin resolution routes now require the admin key and a live signed
owner cookie verified by `require_named_owner`, including the same origin
and logout checks as the dashboard. The JSON `MediaResolution` contract
requires integer `project_id` and strings `amount`, `currency`, `reference`.
Old evidence-only requests cannot authorize a settlement. The URL and
success response fields remain stable. Upgrade callers before rollout.

### Charge

`close_hold(ref, "charge")` books the CONFIRMED amount as spend, not the held estimate. It may
be above or below the estimate and is recorded as entered. In one transaction under the budget
lock: `record_usage` (status `error`, error kind `HoldCharged`, cost = confirmed amount,
reservation = the hold) refunds the estimate and books the actual; the receipt moves to
`settled`; a non-speech job's error message becomes `<capability> outcome resolved: billed`
(tenant-visible, so it names no reference or amount); the `hold.charge` audit row, with the
reference, amount and operator, is written. Vivix: `recover_submission` first if the state is
`submitting`, then reconcile with actual = the confirmed amount; the evidence
(`<reference>: <amount> USD`) goes to the ledger's `billing_evidence` (not shown to tenants),
and the audit row is written in the ledger's settlement transaction.

### Refusals

Checked in this order, with nothing written. The rules apply to charge and refund alike
unless noted:

- Operator and input rules above (including `CHARGE_ZERO` / `REFUND_NONZERO`).
- Hold not listed (closed, or its job running): "This hold is already closed, or its job is
  still running." The listing is re-read under the budget lock before any write.
- Kind unknown: no job row and the model does not name a kind.
- Key deleted: the hold can only be settled by hand.
- Project deleted: charge only, since spend cannot be booked to it.
- A provider reference: a media receipt with a provider id, a Vivix `task_id`, or a kept provider
  response showing acceptance (`video_id=` in the body, or a 2xx POST). The hold stays held at
  any age and neither action is offered; the panel shows why and the next step
  (`unknown_hold_references.py`). If the reconcile route would work, it names
  `GET` then `POST /admin/media/jobs/<job id>/reconcile` (`reconcile_next`). Otherwise the hold
  is shown as **undetermined** (`undetermined`) with the reason and the last step left:
  job row gone, job not waiting for reconciliation, receipt mismatch, project disabled or
  without video scope, original key gone, changed or disabled, accepted call with no stored
  id, or a Vivix task id. Nothing closes such a hold from the panel.
- Non-speech media whose job row is not `error` (or not in the receipt's project or capability):
  "The job did not end in error, so the resolution path refuses it." Speech is exempt.
- An error raised while moving the money (`MediaUnknown`, `VideoRejected`, `ValueError`) is
  returned as the refusal text.
- A reference already used by a closing row (see Operator input).

Each refusal is audited as `hold.charge_refused` / `hold.refund_refused`: target = the hold
ref, metadata `reason` only. The submitted input is never recorded, since it may be anything.

### Refund

`close_hold(ref, "refund")` (amount 0) releases the hold: state `released`, `refund_debit`
against the hold's own window, no usage row. A non-speech job's error message becomes
the `RESOLVED_NO_SUBMISSION` text with no reference or amount (tenant-visible), and
`completed_at` is set if empty. The `hold.refund` audit row carries the reference and operator.
Speech: the job message is unchanged and keeps `speech_outcome_unknown`. Vivix: reconcile with
actual 0. The `hold.refund` audit row is written in the same transaction.

### Audit record

A success writes `hold.charge` / `hold.refund` in the same transaction as the money, under the
budget lock. The row's `action` and `actor` (`tg:<telegram id>`; the admin key cannot close a
hold) are columns. Its target is the reference, lower-cased. Its metadata holds only: `hold`
(hold ref), `job_id`, `project_id`, `kind`, `amount_usd` (the confirmed amount), `currency`,
`reference`, `operator`. No model, held amount, client IP or attempt id. These rows follow
ordinary audit retention (`AUDIT_RETENTION_DAYS`, see [deploy-ops.md](deploy-ops.md)). See
[dashboard.md](dashboard.md) for the POST contract.
