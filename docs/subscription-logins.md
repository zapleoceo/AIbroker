# Subscription logins: health, one-shot alerts, dashboard re-login

Added 2026-11-11. Covers the three subscription worker slots in `ACCOUNT_CHOICES`
(`agent/account_choices.py`): `claude-sub/owner`, `claude-sub/claude-2` (Claude Code) and
`codex-sub/owner` (Codex). Before this, a dropped login showed up only as failing runs
(e.g. `claude-2`: `billing_mode_refused: CLI did not positively report subscription mode`)
and the only fix was SSH plus an interactive `/login` inside the container.

OpenCode Go is not one of these slots: it has its own sign-in in a separate container. See
[opencode-login.md](opencode-login.md).

## What the owner sees

- **Dashboard → Subscriptions** (`/dashboard/subscriptions`): one card per slot with its
  name, app, mailbox, plan, worker slot, when it was last checked and a status chip
  (Working / Not signed in / Login broken / Worker silent / No data yet), plus a
  **Sign in again** button.
- **Telegram**: one message when a login drops, one when it works again. Nothing repeats
  while the state stays the same.

### Names

`display_name()` (`agent/login_identity.py`) builds `CLD_XXXX` for Claude Code and
`GPT_XXXX` for Codex, where `XXXX` is the first four letters/digits of the mailbox login,
upper-cased: `zaporozec_d@itstep.org` → `CLD_ZAPO` / `GPT_ZAPO`. The name follows the
mailbox the CLI itself reports, so signing a slot in with another account renames it on the
next check. A slot that never reported a mailbox shows `CLD_<worker id>` (e.g.
`CLD_claude-2`). This is a display name only: the stored account id (`owner`, `claude-2`)
is unchanged, because runs, resumable sessions, project policies (`claude-sub/owner`) and
container env (`AGENT_ACCOUNT_ID`) all key on it.

## How health is measured

Each subscription worker runs `login_loop()` (`agent/login_worker.py`) next to its job loop.
`worker_login_identity()` resolves the worker's own slot: the provider from its single
capability, the account from `AGENT_ACCOUNT_ID` (the Codex worker has none and serves
`owner`). Every `AGENT_LOGIN_PROBE_S` (300 s) `login_step()` asks the CLI:

- Claude: `probe_claude()` runs `claude auth status`; `parse_claude_status()` reads
  `loggedIn`, `authMethod`, `email`, `subscriptionType`, `orgName`. Only
  `authMethod == "claude.ai"` counts as a subscription login (an API-key login does not).
- Codex: `probe_codex()` asks `codex app-server` the official `account/read`;
  `parse_codex_account()` accepts `{"account": {"type": "chatgpt", "email", "planType"}}`.
  The mailbox comes from the CLI, never from `auth.json`.

Both use the same minimal environment as a real run (`cli_env()`, `codex_env()`; no DB URL,
no broker secret) and the run's file credential store (`codex_overrides()`).
`probe()` dispatches by provider; a probe that hangs past 40 s reports "timed out".
Every parser returns a `LoginReport` (`logged_in`, `email`, `plan`, `detail`); CLI output is
passed through `strip_ansi()` first, because Codex colours its output. A probe that cannot
ask the CLI at all (timeout, no answer) returns `failed=True`; `record_status()` then writes
nothing, so the row ages into `stale` and never sends a false "dropped" alert.
`kill_group()` ends a probe or a sign-in by killing the CLI's whole process group:
`codex app-server` starts helpers that inherit our pipes, and killing only the main pid
left `wait()` hanging, so every Codex probe hit the 40 s timeout although the answer came
in under a second (prod 2026-11-11).

`record_status()` (`agent/login_status.py`) upserts `agent_login_status`
(`AgentLoginStatusRow`, migration 027; primary key `(provider, account_id)`).
The last known mailbox survives a logout (a logged-out CLI reports none) so the alert can
still name it. `known_email()` reads it back to pre-fill the next sign-in page.

`changed_at` is the start of the current identity. It moves when `logged_in` flips, when a
console sign-in completes (`record_status(..., signed_in=True)`, sent by `run_login`), and when
the CLI names a mailbox different from the stored one, including the first one after none. A
cancelled or failed sign-in leaves the old login in place and does not move it. Any sign-in
attempt, and any identity change, clears `model_discovery` and `quota_reading`.

A logged-in CLI that names no mailbox is not a new login. `record_status` then stores
`mailbox_since: null` (`MAILBOX_KEY`) in `model_discovery` and keeps `changed_at`. This keeps a
`broken` verdict and the quota measurement. When the same mailbox is named again,
`mailbox_since` becomes that time. Runs from the gap do not count. No `mailbox_since` key means
the identity starts at `changed_at`. `identity_since(row)` (`AccountLogin.identity_since`) gives
the start, or null when it is unknown. No migration is needed.

### Verdict

`verdict()` turns a row plus run history into one state, and both the page and the alert use
`account_logins()`, which applies it to every slot, so they can never disagree:

| State | Rule |
|---|---|
| `unknown` | the worker has never reported |
| `stale` | no report for 20 min (`STALE_AFTER`, four missed probes) |
| `logged_out` | the CLI says it is not signed in |
| `broken` | signed in, but the newest run that failed with an account-down code (`ACCOUNT_DOWN_CODES`: `auth_refresh_failed`, `subscription_disabled`) is newer than both the last completed run and the last login change |
| `ok` | otherwise |

`broken` is cleared by a later successful run, a completed sign-in or another mailbox. A
cancelled sign-in or a missing mailbox does not clear it. Ordinary failures (bad JSON,
quota waits) never count. `AccountLogin` is the per-slot result.

## One-shot Telegram alerts

`check_subscription_logins()` (`agent/login_alerts.py`) runs on every monitor tick. Per slot
the key is `sub_login:<provider>/<account>`:

- `logged_out` / `broken` → `alert(..., throttle_min=10 years)`: sent once, then suppressed
  for as long as the notifier state file exists.
- `ok` → `recover(...)`: sent only if that state file exists, and deletes it, so the next drop
  alerts again.
- `stale` / `unknown` → nothing either way (a restarting worker must not cause a flap).

`down_message()` / `up_message()` name the slot, the app, the mailbox and link the
Subscriptions page:

```
⚠️ aibroker
🔌 Подписка отвалилась: CLD_DEMO
Приложение: Claude Code (claude-sub/claude-2)
Ящик: demoniwwwe@gmail.com
Админка: https://aib.zapleo.com/dashboard/subscriptions
Причина: сессия не залогинена
```

## Re-login from the dashboard

The api never runs a CLI or touches a credential: the dashboard opens a row in
`agent_login_sessions` (`AgentLoginSessionRow`, migration 027) and the slot's own worker carries it out.
Every transition is a compare-and-swap on `state` (`login_sessions.py`), so a cancel can never
race a code submit:

`requested` → `starting` → `awaiting_user` → (`code_submitted` → `verifying`) →
`done` | `failed` | `expired` | `cancelled`

| Step | Who | Function |
|---|---|---|
| **Sign in again** | dashboard | `subscription_login_start()` → `start_session()` (cancels any unfinished one of the slot) |
| claim | worker | `claim_requested()` |
| run the CLI | worker | `run_login()` (`agent/login_flow.py`) |
| show link / code | dashboard | `subscriptions_page()`, `subscription_login_panel()` with `panel_view()` |
| paste the Claude code | dashboard | `subscription_login_code()` → `submit_code()` |
| hand the code over | worker | `take_code()` |
| cancel | dashboard | `subscription_login_cancel()` → `cancel_session()` |
| hold runs back while the new credentials are swapped in | worker | `runs_held_back()` (`agent/login_gate.py`); `login_pending()` is what the claim checks |
| result | worker | `finish()`, then a fresh probe and `record_status()` |

Other helpers: `latest_session()`, `get_login()`, `advance()`, `is_over()`, and `expire_orphans()`, which at
worker start-up expires sessions a previous process was running.

**Claude** — `claude auth login --claudeai [--email <last known mailbox>]` prints a sign-in
link (`parse_login_url()` accepts only `claude.com`, `claude.ai` and `auth.openai.com` https
links) and waits for the code on stdin. The owner opens the link, signs in to the account the
slot should use, and pastes the code into the dashboard. The CLI signs in to a staging
directory, never to the live files; the swap is described below. The panel stops polling while the
code box is open, so a refresh never wipes a half-pasted code.
Since 2.1.330 the CLI prints a short link by default. The worker sets
`CLAUDE_CODE_FULL_SIGN_IN_LINK=1` so the CLI prints the full link that `parse_login_url()` accepts.

**Codex** — `codex login` (browser flow, NOT `--device-auth`, which needs device-code sign-in
enabled in the ChatGPT security settings first) prints a sign-in link and listens on
`127.0.0.1:1455` inside the worker. The owner signs in; the browser is then sent to
`http://127.0.0.1:1455/auth/callback?code=...` and cannot open it - expected. The owner
pastes that full address; `codex_callback()` accepts only http on `127.0.0.1`/`localhost`
port 1455 with the callback path and a `code`, and rebuilds the address from its query, so a
pasted line can never point the worker at another host. The worker replays it locally.
The CLI saves `auth.json` FIRST, then answers 302 to its own `/success` page and exits only
once `/success` is requested (`codex-rs/login/src/server.rs`), so the replay follows
redirects on that same listener only (never off it, at most 3). As a second safety net, an
`auth.json` that appears in the staging home counts as success even if the CLI never exits.
Prod 2026-11-11 (session 4): without both, the owner's successful sign-in sat waiting for
`/success`, timed out and was thrown away with the staging home. A CLI that neither exits
nor writes credentials within 120 s now fails with "the CLI did not finish after the
sign-in" instead of a misleading "time limit".

The Codex sign-in runs in a STAGING home (`$CODEX_HOME/.login-<session>`), and the new
`auth.json` replaces the live one (atomic rename, mode 600, fsynced before and after the rename: `sync()` in
`agent/login_install.py`) only after the CLI succeeded.
Running `codex login` straight in the live home deleted the working login as soon as the
sign-in started (prod 2026-11-11 16:48: a cancelled re-login left Codex logged out). A
cancelled, expired or failed sign-in now leaves the working login untouched; the staging
home is always removed.

Time limits: the link must appear within 45 s, the Claude code within
`AGENT_LOGIN_CODE_WAIT_S` (600 s) for both apps, the CLI must exit
within 120 s of receiving the code. Each outcome ends in a terminal state with a message;
the CLI output tail is shown on failure with the code replaced by `***`.

### Credentials are swapped in only while no run is in flight

A running CLI keeps the old credentials in memory and may write them back at a token refresh,
over a new login. So the live credential files are replaced only while no run of the same
login is in flight (`agent/login_gate.py`). Both apps sign in to a staging home, so the CLI
never writes the live files, and runs are held back only for the swap itself, for both apps:

- `runs_held_back()` takes a lease row in `agent_session_leases` (account `__login__`, session
  `<capability>:<AGENT_ACCOUNT_ID>`) and waits until this worker's lane has no `running` run.
  It yields a `Hold`. While that lease is live (`lock.lease_live()`), `claim_agent_runs` claims
  nothing; queued runs stay `pending` with no events and no retry count. A claim is re-checked
  after it commits and is undone if a re-login started in between (`login_pending()`).
- Each account and lane has its own lease. A re-login of one Claude account does not pause the
  other Claude account or Codex, and a Codex re-login does not pause the Claude slots.
- `await hold.problem()` is asked immediately before anything is written. It renews the lease. If the lease is expired, taken over or cannot be renewed, the
  session ends `failed` with "lost the hold on running jobs"; a cancel ends it `cancelled`.
  Nothing is written in either case.
- **Codex and Claude alike:** the sign-in runs in a staging home and touches no live file. The
  lane is waited on, and the lease taken, only for the swap, which is checked with
  `hold.problem()` first. A cancel, a timeout or a failed sign-in therefore never holds runs back.
- **Claude:** the swap is `install_claude()` (below). Nothing is rolled back, because the live
  files were never written by the CLI.
- A session ends `done` only if the CLI flow itself succeeded. A probe that still sees the old
  login does not turn a failed sign-in into `done`; it ends `failed`.
- While waiting, the panel shows "waiting for running jobs to finish". Cancel works and keeps the
  old login (`is_over()`). The wait is capped at 7800 s (`WAIT_MAX_S`); then the session is
  `failed` with a message and the old login is kept (the swap is skipped).
- A lease left by a killed worker expires by itself (TTL about 120 s).
- Not verified: whether the real CLIs actually write old credentials back. The broker only
  no longer allows the overlap.

### Installing a new Claude login (`agent/login_install.py`)

- `claude auth login` runs with `CLAUDE_CONFIG_DIR` AND `HOME` both set to the staging directory
  `$CLAUDE_CONFIG_DIR/.login-<session>`. In the worker image `HOME` is the live config dir, so it
  is moved as well. The CLI is never given the live files. The staging directory is removed in
  every outcome.
- On success `install_claude()` takes `.credentials.json` and ONLY the `oauthAccount` key of the
  staged `.claude.json`; the rest of the live `.claude.json` is kept. Both are written aside in
  the staging directory and fsynced, one directory rename to `.login-ready` commits the pair, and
  then both are moved into the live directory.
- It fails closed, with the old login kept, when the CLI wrote no `.credentials.json`, when the staged
  `.claude.json` is missing or has no `oauthAccount` key, when files are unreadable, or when the live
  `.claude.json` is not a JSON object.
- `recover()` runs at worker start through `run_worker.recover_logins()`, before anything is
  claimed, for each capability's home: it finishes a committed `.login-ready` pair and removes
  unfinished `.login-*` staging directories.
- Crash guarantee: a worker killed at any instant leaves each live file whole. After the next
  start both files are old (killed before the commit) or both are new (killed after it). Between
  a kill after the commit and the next start the two files may differ in age.
- Not verified against the real CLI. The public Claude Code docs say `CLAUDE_CONFIG_DIR` relocates
  `.credentials.json` and `.claude.json`, but the pinned version's `auth login` has not been run
  this way. The following are assumptions: that it signs in successfully in an empty config dir,
  that `oauthAccount` is the only account part it needs in `.claude.json`, and that it writes
  nothing needed outside those two files. The first real re-login after a deploy should be checked
  from the dashboard: the panel, and the next login check.

### Why the pasted line is sealed, not Fernet-encrypted

Workers deliberately run with a placeholder `TOKEN_SECRET` (docker-compose.yml): a compromised
worker must not be able to decrypt the API keys. So the code is sealed per login instead
(`agent/login_seal.py`): the worker makes a fresh RSA-2048 key with `new_key()` and publishes
only `public_pem()` on the session row; `submit_code()` encrypts the pasted code with `seal()`
(a one-time AES-256-GCM key encrypts the text, RSA-OAEP-SHA256 wraps that key, because a
Codex callback address is longer than plain RSA can carry; up to 4096 bytes); the worker
opens it with `unseal()`. The private key exists only in that worker
process's memory, so neither the database nor its readers can recover the code. `take_code()`
clears `code_sealed` in the same update that hands it over, and `finish()` clears the public
key and any sealed code. The code is never logged or audited; the audit log
records only `subscription.relogin`, `subscription.relogin.code` (with `ok=`) and
`subscription.relogin.cancel`.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `AGENT_LOGIN_ENABLED` | `true` | `false` stops the worker's probe and re-login loop |
| `AGENT_LOGIN_PROBE_S` | `300` | how often each worker checks its login |
| `AGENT_LOGIN_CODE_WAIT_S` | `600` | how long a Claude sign-in waits for the pasted code |

## Deploy

Apply migration 027 **before** the new images start (the workers write the new tables):

```sh
docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
  < /var/www/aibroker/infra/sql/migrations/027_agent_logins.sql
```

Then rebuild/restart api, monitor and the three `agent-worker*` services (compose profile
`agent`). Within one probe interval every slot shows a state; a slot that is already logged
out sends its one "dropped" message at the first monitor tick after that.

The first worker start after this deploy runs `recover_logins()`; nothing has to be run by hand.
A Claude slot's first dashboard re-login after the deploy goes through the new staging and swap
(see "Installing a new Claude login"); check it as described there.

## Quota measurement

After every login check the login loop calls `refresh_quota` (`agent/quota_reading.py`) through
`QuotaClock` (`agent/login_worker.py`). It measures only a signed-in login and at most once per
`QUOTA_REFRESH` (9 min), so at the default `AGENT_LOGIN_PROBE_S` (300 s) every second check takes a
measurement. It does nothing while a sign-in is pending (`login_pending`). It takes the same lease keys
as model discovery: `__codex_auth__` / `refresh` for Codex, `__model_discovery__` / `<provider>:<account>`
for Claude. While a starting run holds that lease, `refresh_quota` returns `False` and is called again
every `QUOTA_RETRY_S` (5 s), not at the next login check. The log has one `quota measurement of ... skipped`
at the first busy try and one `got the login lock after N s` at the end.

`probe_quota` (`agent/quota_probe.py`) asks the worker's own CLI for its usage. No model turn runs:

- Codex: `account/rateLimits/read` over `codex app-server`. `parse_codex_limits` takes the `codex`
  limit (`rateLimitsByLimitId`, else `rateLimits`). Its primary and secondary windows of 300 and 10080
  minutes become `5h` and `week`. Other lengths and other limits are left out. A weekly window next
  to an explicit `null` (the Codex Pro answer names the week only) adds `{window: "5h",
  not_applicable: true}`: the plan has no 5-hour window. A missing key or an unstarted window does not.
- Claude Code: the `get_usage` control request of a `claude -p` stream-json session that never gets a
  prompt. The worker sends `initialize`, then `get_usage`, closes the input and gives the CLI 5 s to exit
  by itself. It kills the process group in any case. `parse_claude_usage` takes `five_hour` and
  `seven_day` of `rate_limits` as `5h` and `week`. One-model windows are left out, and
  `rate_limits_available: false` gives an empty list.

In both, a window without a reset time (it has not started) is left out, and `percent_used` is capped at
100. A call that times out after `QUOTA_TIMEOUT_S` (40 s), or gives no usable answer, changes nothing:
the old reading ages out by itself.

The result is stored in `agent_login_status.quota_reading` as `QuotaReading`: `measured_at` (naive UTC)
and `windows` as `{window, percent_used, resets_at}`, and `subject` when it is known (a digest of the account id; see [Which subscription a login is](#which-subscription-a-login-is)). `stored_reading` reads it. `current_reading` returns
it only while it is at most `QUOTA_STALE_AFTER` (1 h) old and not from before the current sign-in. A
changed login clears it (`record_status`). The capacity answer uses `last_reading`, the same without the age
limit: it carries `measured_at`, and its reader decides what an old one is worth; see Capacity in
[agent-runs.md](agent-runs.md). `current_reading` also ends a pause early (`agent/quota_recovery.py`): providers
sometimes give the quota back before the reset the CLI named. `current_readings` loads the
measurements, and `Readings.disprove` drops a limit message when a later measurement shows the same
account window (`limit_window`) below `RECOVERED_BELOW_PERCENT` (95). A limit of one model (the message names Opus,
Sonnet, Haiku or Fable anywhere), a message that names no window (Codex) and an account-down failure keep their pause. So does a measurement that
cannot be read or is dated in the future (`CLOCK_SLACK`).

Both wire shapes come from the protocol types of the pinned CLI versions (codex 0.171, agent SDK
0.3.354). They have NOT been verified against a real login yet.

Apply [migration 043](../infra/sql/migrations/043_subscription_quota.sql) **before** the new images
start. The deploy refuses without the column (`infra/sql/required-schema.txt`):

```sh
docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
  < /var/www/aibroker/infra/sql/migrations/043_subscription_quota.sql
```

Then rebuild/restart api and the three `agent-worker*` services.

The same login check calls `refresh_listing` after `refresh_quota`, under the same lease keys.
Both use `claude_session` / `ClaudeSession` in `agent/quota_probe.py`, the shared prompt-free
control session. The model list it reads is described in
[Models an account offers](subscription-models.md#models-an-account-offers).

### Which subscription a login is

`agent/subscription_identity.py` tells whether two logins are the same real subscription, without storing whose it is. `read_subject(provider)` reads the provider's own account id from the worker's files and keeps only a SHA-256 digest of it:

- Claude: `accountUuid` and `organizationUuid` of `oauthAccount` in `$CLAUDE_CONFIG_DIR/.claude.json`. Both are needed, because one account can sit in several organizations, each with its own limits.
- Codex: `account_id` of `tokens` in `$CODEX_HOME/auth.json`, the workspace id. No token is decoded.

Only real UUIDs are accepted. A missing or unreadable file, or a missing id, gives no digest. The worker reads the ids before and after the usage probe; if they differ (a sign-in happened in between), that reading gets no digest. The JSON field names come from knowledge of the CLIs and are NOT verified against a real login yet.

The digest is stored as the optional key `subject` of `quota_reading` (no migration). The API turns it into `account.account_fingerprint` in the capacity answer (see [agent-runs.md](agent-runs.md)). The fingerprint is 16 hex characters, HMAC-SHA256 with the existing `TOKEN_SECRET` and a domain-separation label. Workers hold only a placeholder secret, so only the API computes it. Two logins of one real subscription get the same value. Two members of one ChatGPT workspace get the same value too: the caller then counts them as one, which is the careful side. The value changes if `TOKEN_SECRET` is rotated.

After the deploy the value appears with the first new measurement, up to about 15 minutes later. Deploy workers and API together. An old worker or an old reading simply gives no field.

## Model discovery for Office


The worker's `refresh_worker_models` runs alongside its login check and attempts discovery
at most once every 12 hours per login. It is on by default; `AGENT_CODEX_DISCOVERY_ENABLED`,
`AGENT_CLAUDE_DISCOVERY_ENABLED` or `AGENT_CLAUDE2_DISCOVERY_ENABLED` set to `false` turns it off for the matching
Compose worker. They map to `AGENT_SUBSCRIPTION_DISCOVERY_ENABLED` inside that worker.
Apply [migration 041](../infra/sql/migrations/041_subscription_discovery.sql) before the upgrade.

`probe_codex_models` uses the same forced ChatGPT login and `model/list` over App Server.
Its visible versioned models are candidates. The newest Terra candidate must complete a
short, no-tool turn on that subscription, with a matching thread model and no reroute. This
confirms routing as reported by App Server. For Claude, the official `haiku` alias must
produce a completed turn with an exact Haiku version in the provider's response metadata.
The prompt is fixed synthetic text in an empty temporary workspace. Both canaries pass
the existing billing guard and require verified paid continuation off for their own login.
While the Claude flag is false, Claude discovery never attempts a model call.
The dispatcher checks the primary login against `AGENT_PAID_CONTINUATION_VERIFIED_OFF`
and the second login against `AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF`.
Both default to false in the dispatcher. This release leaves those deployment
settings untouched. Verify Extra usage in the corresponding account before enabling
its route. A worker flag alone cannot attest to the current account setting.

Before inference, the canary checks the worker account ID and the exact CLI
authentication method and provider for the subscription. Its proof records the
worker account and subscription billing alongside the model, evidence kind and
timestamp. A mismatch invalidates the proof. Codex evidence here establishes
completion on the configured thread without a reported reroute. It cannot
populate response-level `model_served`. An empty or incomplete catalog keeps
the prior evidence with its original expiry.

`current_model_proof` accepts a current login's fresh evidence for up to 36 hours.
The Subscriptions page shows the verified exact model. A failed refresh leaves earlier
evidence usable until expiry, subject to a recent login report and the discovered model
remaining in the latest successful list. A changed login discards prior evidence.

`queue_model_proofs` reads current proof for the account a queue can use. For subscribed
Terra and Haiku, `follow_latest` chooses the highest verified version above the fallback pin
in the same family. `allows_family` and `worker_model_allowed` require the corresponding
explicit project family and account grants. Exact steps and direct calls use configured
pins. The worker rechecks the proof and billing before a discovered model can serve a
queue turn. Without current proof, the resolver can still use its configured verified pins.

### Enabling Terra on the Office queue

1. After the release and migration, enable discovery on the existing Codex worker while the
   active queue still uses its pinned version. Read Subscriptions and verify the `codex-sub/owner`
   row shows a recent Terra result. The read-only queue readiness endpoint and Office
   queue statistics can be checked without any user data or billable API calls.
2. Check the Office project's existing policy has `family:codex-sub/terra` and the proven
   account. Create a draft under `/management/queues/agent.office/versions` using the active
   version's settings, with `follow_latest: true` on the Terra step. Keep its verified pin,
   Gemini free fallback, the deadlines and the other queue settings. Validate the draft with
   the version's `check` endpoint and activate it once the worker's proof is visible.
3. Check the active version and the next ordinary Office dispatch's resolved model and billing
   in the job evidence. The prior queue version is the rollback target if readiness, normal
   dispatch or the configured free fallback regresses. Claude remains eligible only while
   its own billing guards and explicit Haiku and account grants pass.
