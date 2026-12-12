# Security

## Threat model

| Asset | Threat | Mitigation |
|---|---|---|
| Provider API keys at rest | DB dump leaked | Fernet (AES-128 CBC + HMAC-SHA256) with key from `.env`. Encrypted column `api_keys.token_encrypted`. |
| Provider API keys in transit | Logs, wire capture | Only ever sent to the actual provider over TLS by LiteLLM. Never logged. |
| Provider API keys echoed in provider ERROR bodies | `api_keys.last_error`, dashboard, DB backups | Some providers quote the offending key in a 401/403 body. Since 2026-09-07 `_penalize` scrubs key-shaped substrings (`sk-…`, `AIza…`, `gsk_…`, `csk-…`, `Bearer …`, `key=…`) before the reason is persisted or rendered. Before that, this row of the table was not quite true. |
| `X-Admin-Key` | Brute force, replay | High-entropy random (48 bytes). HMAC compare. Not stored anywhere except server `.env`. |
| `X-Project-Key` | DB compromise → revealing keys | Stored as `sha256(plain).hexdigest()` only. Plaintext prefix (12 chars) for ops display. |
| Dashboard sessions | Cookie theft | HMAC-SHA256 signed (`<uid>.<exp>.<sig>`), `httponly`, `secure`, `samesite=lax`, 30d TTL. Single owner. |
| Deploy SSH key | Server takeover | Restricted in `authorized_keys`: `command="..." + no-pty + no-*-forwarding`. Worst case attacker re-runs our deploy. |
| Agent results after revocation | Owner removes `llm:agent`, the project from `AGENT_ALLOWED_PROJECT_IDS`, or its `AGENT_PROJECT_POLICY` entry, but earlier results stay readable | Every read of an `agent:*` job (`GET /v1/jobs/{id}`, `GET /v1/deep/{id}`) re-authorizes scope, allowlist and policy; agent run reads (`/v1/agent/runs/{id}`, `/events`) re-check policy |
| Telegram login | Spoofed user_id | Verify HMAC-SHA256 over sorted params with secret = `sha256(bot_token)`. Reject if user_id ≠ `OWNER_TELEGRAM_ID`. Reject if `auth_date > 24h old`. |
| Cost cap (`daily_cost_cap_usd`) | Concurrent requests race past the per-key cap (TOCTOU) | `reserve_cost`/`release_cost` use a single atomic `UPDATE ... WHERE ... RETURNING` — Postgres row-locking serializes concurrent writers so the cap can never be overshot. See **Cost guard** in [`routing.md`](routing.md). |

## Self-signup abuse limits

`POST /v1/signup` (`routes/signup.py`, logic in `services/signup.py`, anti-bot checks in
`services/signup_guard.py`) is the one route that creates credentials without auth, so it is boxed in.
The public form is `GET /signup`, which solves the proof of work in the browser.

- **Blast radius per key.** A signed-up project has `daily_cost_cap_usd = 0` (free providers only;
  `cost_guard` refuses any paid estimate) and a lifetime `total_request_cap`: 10 while unverified
  (`SIGNUP_UNVERIFIED_REQUEST_CAP`), 100 once verified (`SIGNUP_REQUEST_CAP`). The cap is enforced
  atomically by `admit_request` in `services/request_cap.py` (`UPDATE ... WHERE used < cap RETURNING`, so
  concurrent requests cannot overshoot). Exhaustion answers `429 {"error": "request_cap_exhausted"}`.
  Verification only ever raises a cap, never lowers it.
- **Proof of work (cost for bots).** Each signup must carry a solved challenge from `GET /v1/signup/challenge`:
  `<issued_unix>.<random hex>.<signature>`, HMAC-signed with `TOKEN_SECRET`, so no table is needed. The
  nonce must give `SIGNUP_POW_BITS` (18) leading zero bits of `sha256(challenge + ":" + nonce)`, about
  260k hashes per signup. A challenge is valid for `SIGNUP_POW_TTL_S` (600 s) and only once: the replay
  guard is a Redis `SET NX` (when `REDIS_URL` is set, with a 0.5 s timeout) and falls back to a per-process
  set. Without Redis, a challenge can be redeemed once per worker. `SIGNUP_POW_BITS=0` switches the check off.
- **Telegram verification (cost for humans).** A project is verified when its owner proves a Telegram
  account with the Login Widget payload, signed with the bot token and at most a day old. It is given at
  signup (`telegram`) or later through `POST /v1/signup/verify`. The Telegram id is stored on the project
  (`projects.signup_telegram_id`, migration 033) and bounds projects per account (`SIGNUP_PER_TELEGRAM`, 2,
  lifetime). Why Telegram rather than email: the broker has no SMTP, the bot already powers the dashboard
  login on this domain, and a Telegram account is phone-backed. Cloudflare Turnstile was not used because it
  needs a site key from the owner's Cloudflare account (a possible follow-up).
- **Disposable email.** A contact email on a built-in list of throwaway domains (`DISPOSABLE_DOMAINS`, subdomains
  included) is refused (`422 disposable_email`). The list is not exhaustive; the per-domain limit and the
  Telegram verification bound the rest.
- **Signup rate.** Four limits, rolling 24h, counted from the `projects` rows (`self_signup`, `signup_ip`,
  `owner_email`, `created_at`): `SIGNUP_PER_IP_PER_DAY` (3, client IP via `client_ip`, the first
  `X-Forwarded-For` entry), `SIGNUP_PER_DAY` (50, global), `SIGNUP_PER_EMAIL_DOMAIN_PER_DAY` (5, per
  contact-email domain), and `SIGNUP_PER_TELEGRAM` (2 projects per Telegram account, lifetime). A refusal is
  `429 signup_rate_limited` with `scope` = `ip`, `global`, `email_domain` or `telegram` and `Retry-After: 3600`.
  `SIGNUP_ENABLED=false` is the kill switch (`403 signup_disabled`). The count-then-insert is not serialised
  across the two workers, so a burst can overshoot a limit by a request or two; the per-key caps bound the spend.
- **Visibility.** Every signup writes an audit row `project.self_signup` (actor `signup`, with contact,
  purpose, IP, Telegram id and whether it was verified). A verification writes `project.signup_verified`.
  The owner gets a Telegram alert (`alert("self_signup")`, throttled to one per 5 minutes) saying whether
  the project is verified. Self-signup projects carry a badge and a filter in the dashboard; delete or
  disable one like any other project.
- **Existing projects.** Manual projects and earlier self-signups are unaffected. Migration 033 adds only
  nullable columns, and caps already stored are kept.
- **Code map.** `signup_endpoint` (`POST /v1/signup`, body `SignupRequest`, answer `SignupResponse` /
  `SignupLimits`) calls `self_signup` (returns `SignupResult`); `signup_challenge` issues the proof of work
  through `issue_challenge`, and `check_pow` (`services/signup_guard.py`) verifies it; `signup_verify` calls
  `verify_signup`. `slugify_name` builds the name. Refusals are the exceptions `SignupDisabled` (403),
  `SignupRateLimited` (429), `SignupNameInvalid` and `SignupContactRefused` (422), `PowInvalid` and
  `SignupTelegramInvalid` (400), and `SignupNotEligible` (409). The request cap raises `RequestCapExhausted`,
  which `main.py` turns into the stable 429 body.
- **Anti-bot names.** `ProofOfWork` is the `pow` object of the signup body; `VerifyRequest` / `VerifyResponse` are the models of `POST /v1/signup/verify`; `is_disposable()` is the throwaway-domain check; `leading_zero_bits()` is the PoW difficulty check; `signup_page` is the `GET /signup` web form handler.
- The `X-Forwarded-For` header is only as trustworthy as the proxy in front; a spoofed header can
  dodge the per-IP limit (not the global one). Lower `SIGNUP_PER_DAY` or flip the kill switch if abused.

## Audit log

Every admin op writes a row to `audit_log`:

```
actor       — 'admin' | 'project:<name>' | 'tg:<user_id>' | 'dashboard'
action      — 'project.create' | 'project.self_signup' | 'key.create' | 'key.disable' | 'cap_block' | 'login.success' | ...
target      — what was acted on (e.g. 'cerebras/eatmeat', 'id=12')
metadata    — JSONB, arbitrary
ip          — best-effort client IP
created_at  — server time
```

(The `vend` action disappeared with vending mode, removed 2026-07-12 —
old `vend` rows remain in the table as history.)

`audit_log` rows are never updated. They are deleted only by retention:
`purge_old_logs` (`services/job_queue.py`) drops `cap_block` rows after 14 days
(`AUDIT_CAPBLOCK_RETENTION_DAYS`) and every other row after 365 days
(`AUDIT_RETENTION_DAYS`); `usage_log` rows go after 120 days
(`USAGE_RETENTION_DAYS`).

## Key leak response runbook

If a provider API key leaks (e.g. accidentally pasted in chat, committed to a public repo):

1. Open `/dashboard`, find the key by `provider/label`, click **disable**.
   Sets `is_active=false` immediately. Selector skips it from now on.
2. Rotate the key with the provider (vendor console).
3. Click **delete** in the dashboard. Audit log records the deletion.
4. Create a fresh key with the new token via the **Add API key** form.
5. The key-create flow probes the new key immediately (quota discovery);
   the background monitor re-confirms on its adaptive cadence
   (dead/cooldown keys every 600s sweep, alive keys ≈ hourly — see
   [providers.md](providers.md#health-probes)).

## Project key leak response

If `X-Project-Key` leaks:

1. `POST /admin/projects` to create a replacement project with the same scopes.
2. Update the client app's `BROKER_PROJECT_KEY` env, redeploy.
3. Revoke the old key: dashboard → the old project → **Delete** (the key stops
   authenticating at once; usage history keeps its `project_id`), or, to keep
   the project row and its history attached, `UPDATE projects SET
   is_active=false WHERE name='…'` in psql.
4. Review `usage_log` rows for the leaked project (`project_id` +
   `created_at`) for suspicious activity — every proxied call is logged
   there.

## What's NOT covered

- **Rate limiting is at nginx, per project key** (2026-09-07; `infra/nginx-aib.conf`): `limit_req_zone $http_x_project_key … rate=6000r/m` (100 req/s per key, owner decision 2026-10-14), burst 5000, 429 on excess (per-IP `aib_ip` 12000r/m, burst 10000, above the project rate: flood protection only). Raised 2026-10-14 from 600r/m / burst 200 after that limit returned 334 HTTP 429 to an exam client polling ~170 jobs at once. Requests without a project key (dashboard sessions, `/healthz`) are not limited — nginx skips an empty zone key — and rely on owner-only sessions and the Cloudflare IP restriction instead. There is still no rate limiting INSIDE the app, so a request that bypasses nginx (none can, from outside: `api` binds 127.0.0.1 only) is unlimited.
- **Per-IP rate limit too** (2026-10-03): `infra/nginx-aib.conf` adds `limit_req_zone $binary_remote_addr zone=aib_ip ... rate=12000r/m` (burst 10000) next to the per-project zone, because requests with an empty or forged `X-Project-Key` skipped the project zone entirely. It was only actually applied on prod on 2026-11-22: before that the server file lacked the zone, so such requests were not rate-limited. The repo file is now copied to the server as a whole (see the nginx section in `docs/deploy-ops.md`).
- **No mTLS** between projects and broker. We rely on `X-Project-Key` over TLS to CF, then HTTP from CF to origin.
- **No KMS** — `TOKEN_SECRET` is on disk. If someone roots the box, all keys can be decrypted.
- **No PII redaction** in audit_log. Today we don't log message bodies — but if that changes, redact first.

## Site review hardening (2026-10-02)

- **Security headers** on every response (`main._SecurityHeadersMiddleware`, pure-ASGI middleware; a header a route already set is kept): `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`, `X-Frame-Options: DENY`, `Content-Security-Policy: frame-ancestors 'none'`, `Strict-Transport-Security: max-age=31536000`. The CSP is deliberately `frame-ancestors` only — the pages use inline `<script>`/`<style>` and the Telegram login widget, so no `script-src`/`style-src`. HSTS carries no `includeSubDomains`/`preload`.
- **`GET /v1/health`** is still public with the same top-level `providers` key, but an anonymous caller gets ONE aggregate row (`provider: "all"`, summed alive/cooldown/dead/total) plus `detail: false`; per-provider rows need a valid `X-Admin-Key` or owner session (`health._is_privileged`, `health._aggregate_health`). The per-provider split was a map of which free pools to exhaust.
- **`/openapi.json`** stays public but no longer lists `/dashboard/*`, `/admin/*`, `/login`, `/logout`, `/api/tg_login` (`include_in_schema=False` on the dashboard and admin routers).
- **Provider validation:** `POST /admin/keys` answers 400 and `POST /dashboard/keys/create` flashes an error for a provider outside the provider registry; the dashboard also refuses to add a key for a provider that is in no routing chain (mistral today). The scope-checkbox tooltip now HTML-escapes the provider.
- **Dashboard forms:** cost caps parse through `dashboard._parse_cost_cap` (blank = none; junk, negative, `nan`, `inf` -> flash instead of a 500 or a cap that never trips); flash redirects are percent-encoded (`dashboard._flash_url`); key labels and project names are capped at 100 characters (`_MAX_NAME_LEN`). `GET /logout` (`dashboard.logout_get`) no longer logs out — it redirects to `/dashboard`; the nav button POSTs `/logout`.
- **Editing a key whose provider is in no chain** keeps its stored scopes (all of its scope boxes are disabled, so the form submits none).
- **Privacy wording** on the landing page: request bodies are not logged, but async job payloads (`/v1/jobs`, `/v1/deep`, `/v1/transcribe/jobs`) are stored in `deep_jobs` and purged after `JOB_RETENTION_DAYS` (default 7).

## HTTP client request-URL logging

- `configure_logging()` (`aibroker.logging_setup`) is the single logging setup for every process: api, monitor and agent workers.
- The `httpx` and `httpcore` loggers are pinned to WARNING whatever `LOG_LEVEL` says. At INFO they print every request URL, and some upstream URLs carry a credential in the path or query, so monitor and worker logs contain no `HTTP Request: ...` lines.
- Do not lower these loggers to INFO or DEBUG for troubleshooting. Log the request outcome in application code instead, without the URL.
