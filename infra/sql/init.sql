-- Full broker schema. Idempotent. Runs on first postgres start via
-- /docker-entrypoint-initdb.d, and is the disaster-recovery source of truth for
-- a fresh volume — so it MUST stay in sync with infra/sql/migrations/*.sql.
-- There is no Alembic; migrations are hand-applied via psql on prod, and every
-- one of them is folded in below. When you add a migration, fold it in here too.

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ─── Projects (client apps that consume the broker) ─────────────────────────
CREATE TABLE IF NOT EXISTS projects (
  id BIGSERIAL PRIMARY KEY,
  name VARCHAR(100) NOT NULL UNIQUE,
  owner_email VARCHAR(255),
  project_key_hash VARCHAR(255) NOT NULL,   -- bcrypt of X-Project-Key
  project_key_prefix VARCHAR(20) NOT NULL,  -- first chars for ops display
  allowed_scopes JSONB NOT NULL DEFAULT '[]'::jsonb,
  daily_cost_cap_usd DOUBLE PRECISION,
  monthly_cost_cap_usd DOUBLE PRECISION,
  total_request_cap INTEGER,                -- lifetime client-request cap; NULL = unlimited
  total_requests_used INTEGER NOT NULL DEFAULT 0,
  self_signup BOOLEAN NOT NULL DEFAULT FALSE,
  signup_ip VARCHAR(64),
  signup_verified_at TIMESTAMP,                     -- 033: Telegram-verified self-signup
  signup_telegram_id BIGINT,                        -- 033
  is_active BOOLEAN NOT NULL DEFAULT TRUE,
  notes TEXT NOT NULL DEFAULT '',
  agent_enabled BOOLEAN NOT NULL DEFAULT FALSE,     -- 026: dashboard agent access
  agent_models JSONB NOT NULL DEFAULT '[]'::jsonb,  -- 026: bare model ids or "*"
  agent_accounts JSONB NOT NULL DEFAULT '[]'::jsonb, -- 026: account labels, preference order
  created_at TIMESTAMP NOT NULL DEFAULT now(),
  updated_at TIMESTAMP NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_projects_active ON projects(is_active);
CREATE INDEX IF NOT EXISTS ix_projects_self_signup_created ON projects(created_at) WHERE self_signup;
CREATE INDEX IF NOT EXISTS ix_projects_signup_telegram
  ON projects(signup_telegram_id) WHERE signup_telegram_id IS NOT NULL;

-- ─── API keys (the actual provider credentials) ─────────────────────────────
CREATE TABLE IF NOT EXISTS api_keys (
  id BIGSERIAL PRIMARY KEY,
  provider VARCHAR(50) NOT NULL,
  label VARCHAR(100) NOT NULL,
  tier VARCHAR(10) NOT NULL DEFAULT 'free',   -- free|paid|trial
  scopes JSONB NOT NULL DEFAULT '[]'::jsonb,  -- ['llm:chat','llm:embed',...]
  token_encrypted TEXT NOT NULL,              -- Fernet
  is_active BOOLEAN NOT NULL DEFAULT TRUE,
  is_alive BOOLEAN NOT NULL DEFAULT TRUE,     -- set by monitor
  is_reserve BOOLEAN NOT NULL DEFAULT FALSE,  -- reserved lane: picked last in its group
  daily_limit INT NOT NULL DEFAULT 999999,
  daily_used INT NOT NULL DEFAULT 0,
  daily_cost_cap_usd DOUBLE PRECISION,
  daily_cost_used_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
  monthly_cost_cap_usd DOUBLE PRECISION,
  monthly_cost_used_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
  total_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
  daily_reset_at DATE,
  monthly_reset_at DATE,                      -- first day of the UTC month monthly_cost_used_usd belongs to
  cooldown_until TIMESTAMP,
  error_count INT NOT NULL DEFAULT 0,
  last_used_at TIMESTAMP,
  last_alive_check_at TIMESTAMP,
  last_error VARCHAR(200),  -- why the key is currently dead/cooldown ("no funds", etc.)
  account_id VARCHAR(64),  -- non-secret provider config (e.g. cloudflare account ID)
  notes TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMP NOT NULL DEFAULT now(),
  CONSTRAINT uq_api_keys_provider_label UNIQUE (provider, label)
);
CREATE INDEX IF NOT EXISTS ix_api_keys_provider_active ON api_keys(provider, is_active, is_alive);
CREATE INDEX IF NOT EXISTS ix_api_keys_lru ON api_keys(is_reserve, last_used_at NULLS FIRST);

-- ─── Active leases (vending mode: key checked out, not yet reported) ────────
CREATE TABLE IF NOT EXISTS leases (
  id VARCHAR(64) PRIMARY KEY,                 -- lse_<random>
  api_key_id BIGINT NOT NULL REFERENCES api_keys(id) ON DELETE CASCADE,
  project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  workflow VARCHAR(50),
  request_meta JSONB NOT NULL DEFAULT '{}'::jsonb,
  leased_at TIMESTAMP NOT NULL DEFAULT now(),
  lease_until TIMESTAMP NOT NULL,
  released_at TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_leases_open ON leases(lease_until) WHERE released_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_leases_project ON leases(project_id, leased_at);

-- ─── Usage log (every successful + failed call, source of truth for billing)─
CREATE TABLE IF NOT EXISTS usage_log (
  id BIGSERIAL PRIMARY KEY,
  api_key_id BIGINT REFERENCES api_keys(id) ON DELETE SET NULL,
  project_id BIGINT REFERENCES projects(id) ON DELETE SET NULL,
  lease_id VARCHAR(64) REFERENCES leases(id) ON DELETE SET NULL,
  provider VARCHAR(50) NOT NULL,
  model VARCHAR(100),
  capability VARCHAR(30),
  workflow VARCHAR(50),
  tokens_in INT NOT NULL DEFAULT 0,
  tokens_out INT NOT NULL DEFAULT 0,
  cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
  latency_ms INT,
  status VARCHAR(20) NOT NULL,                -- ok|rate_limit|auth_fail|error
  error_kind VARCHAR(80),
  http_status INT,
  created_at TIMESTAMP NOT NULL DEFAULT now(),
  -- migration 011 (2026-10-02: was missing here, so a fresh DB broke the
  -- dashboard project drill-down that SELECTs u.model_served)
  model_served VARCHAR(120),
  -- migration 015: groups the attempts of one client request (X-Request-Id)
  request_id VARCHAR(64),
  -- migration 032: tier of the key that served the attempt (free|paid|trial)
  key_tier VARCHAR(10)
);
CREATE INDEX IF NOT EXISTS ix_usage_project_date ON usage_log(project_id, created_at);
CREATE INDEX IF NOT EXISTS ix_usage_key_date ON usage_log(api_key_id, created_at);
CREATE INDEX IF NOT EXISTS ix_usage_provider_date ON usage_log(provider, created_at);
CREATE INDEX IF NOT EXISTS ix_usage_request_id ON usage_log(request_id) WHERE request_id IS NOT NULL;

-- ─── Audit log (every admin op, every key checkout) ─────────────────────────
CREATE TABLE IF NOT EXISTS audit_log (
  id BIGSERIAL PRIMARY KEY,
  actor VARCHAR(100) NOT NULL,                -- 'admin' or 'project:<name>'
  action VARCHAR(50) NOT NULL,
  target VARCHAR(120),
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  ip VARCHAR(45),
  created_at TIMESTAMP NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_audit_actor_date ON audit_log(actor, created_at);
CREATE INDEX IF NOT EXISTS ix_audit_action_date ON audit_log(action, created_at);

-- ─── Async jobs (submit + poll). Built for chat:deep, now generic over any ──
-- chat capability (POST /v1/jobs?capability=X) — see services/deep_jobs.py.
-- Table name kept as `deep_jobs`; `capability` records the real type.
CREATE TABLE IF NOT EXISTS deep_jobs (
  id BIGSERIAL PRIMARY KEY,
  project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  capability VARCHAR(30) NOT NULL DEFAULT 'chat:deep',
  status VARCHAR(20) NOT NULL DEFAULT 'pending',   -- pending|running|done|error|cancelled
  request JSONB NOT NULL,
  payload_hash VARCHAR(32),     -- md5(project:capability:canonical request) — in-flight dedup (010)
  result_text TEXT,
  result_meta JSONB,
  error_message TEXT,
  retry_count INTEGER NOT NULL DEFAULT 0,
  worker_deaths INTEGER NOT NULL DEFAULT 0,  -- runs lost to a dead worker (035)
  run_after TIMESTAMP,          -- earliest eligible time (backoff); NULL = now
  started_at TIMESTAMP,         -- when a dispatcher claimed it (→ running)
  created_at TIMESTAMP NOT NULL DEFAULT now(),
  completed_at TIMESTAMP,
  trace_id VARCHAR(128),          -- client correlation id (020)
  labels JSONB,                   -- client labels, <= 8 keys (020)
  idempotency_key VARCHAR(128),   -- unique per project while the row lives (020)
  cancel_requested BOOLEAN NOT NULL DEFAULT false,  -- cooperative cancel of a running plain job (020)
  priority SMALLINT NOT NULL DEFAULT 1              -- claim order: 0 interactive, 1 batch (023)
);
CREATE INDEX IF NOT EXISTS ix_deep_jobs_project_date ON deep_jobs(project_id, created_at);
-- Claim scans (services/job_queue.py, agent/worker.py): eligible pending rows, ORDER BY priority, created_at (023).
CREATE INDEX IF NOT EXISTS ix_deep_jobs_claim_order ON deep_jobs(status, priority, created_at);
-- In-flight dedup lookup in submit_job (migration 010).
CREATE INDEX IF NOT EXISTS ix_deep_jobs_dedup ON deep_jobs(project_id, capability, payload_hash, created_at DESC);
-- Idempotency-Key uniqueness + trace lookup (migration 020).
CREATE UNIQUE INDEX IF NOT EXISTS ux_deep_jobs_idempotency ON deep_jobs(project_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_deep_jobs_trace ON deep_jobs(project_id, trace_id) WHERE trace_id IS NOT NULL;
-- GET /v1/jobs?label.k=v keyset walk + label containment (migration 024).
CREATE INDEX IF NOT EXISTS ix_deep_jobs_project_id ON deep_jobs(project_id, id);
CREATE INDEX IF NOT EXISTS ix_deep_jobs_labels_gin ON deep_jobs USING gin (labels jsonb_path_ops);

-- Agent runs (017): side record + typed event log for `agent:*` deep_jobs rows.
CREATE TABLE IF NOT EXISTS agent_runs (
  run_id BIGINT PRIMARY KEY REFERENCES deep_jobs(id) ON DELETE CASCADE,
  project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  capability VARCHAR(30) NOT NULL,
  task_id VARCHAR(128) NOT NULL,
  account_id VARCHAR(64) NOT NULL,
  session_id VARCHAR(128),
  resume_session_id VARCHAR(128),
  idempotency_key VARCHAR(128),
  workspace TEXT,
  cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
  last_event_at TIMESTAMP,
  last_seq INTEGER NOT NULL DEFAULT 0,
  outcome VARCHAR(20),
  model VARCHAR(128),
  billing_mode VARCHAR(16),
  usage_source VARCHAR(24),
  usage_input_tokens INTEGER,
  usage_output_tokens INTEGER,
  usage_cache_read_tokens INTEGER,
  usage_turns INTEGER,
  cost_usd DOUBLE PRECISION,
  quota_waits INTEGER NOT NULL DEFAULT 0,
  executor_project_key VARCHAR(63),
  executor_paths JSONB NOT NULL DEFAULT '[]'::jsonb
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_agent_runs_idem
  ON agent_runs(project_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
-- 046: one unfinished Claude agent-executor run per project key; Codex runs share a project.
CREATE UNIQUE INDEX IF NOT EXISTS ux_agent_runs_claude_executor_project
  ON agent_runs(executor_project_key)
  WHERE executor_project_key IS NOT NULL AND outcome IS NULL AND capability = 'agent:claude';
CREATE INDEX IF NOT EXISTS ix_agent_runs_session ON agent_runs(project_id, account_id, session_id);
CREATE TABLE IF NOT EXISTS agent_run_events (
  run_id BIGINT NOT NULL REFERENCES deep_jobs(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  ts TIMESTAMP NOT NULL,
  type VARCHAR(32) NOT NULL,
  payload JSONB NOT NULL,
  PRIMARY KEY (run_id, seq)
);

-- Raw bytes of agent job files (025): result_meta.files[].content_ref points here. Additive.
CREATE TABLE IF NOT EXISTS deep_job_files (
  job_id BIGINT NOT NULL REFERENCES deep_jobs(id) ON DELETE CASCADE,
  idx INTEGER NOT NULL,
  sha256 VARCHAR(64) NOT NULL,
  mime VARCHAR(127) NOT NULL,
  size INTEGER NOT NULL,
  expires_at TIMESTAMP,
  data BYTEA NOT NULL,
  PRIMARY KEY (job_id, idx)
);
ALTER TABLE deep_job_files ALTER COLUMN data SET STORAGE EXTERNAL;

-- Agent session leases (018): replaces the Postgres advisory lock, so the agent worker needs only
-- the pgbouncer connection (no direct connection, no session-level lock). Additive.
CREATE TABLE IF NOT EXISTS agent_session_leases (
  account_id VARCHAR(64) NOT NULL,
  session_id VARCHAR(128) NOT NULL,
  run_id BIGINT NOT NULL,
  lease_until TIMESTAMP NOT NULL,
  heartbeat_at TIMESTAMP NOT NULL,
  fence BIGINT NOT NULL DEFAULT 1,   -- +1 per acquisition; writes of a run carry it (fencing)
  PRIMARY KEY (account_id, session_id)
);

-- ─── Folded-in migrations (kept in sync with infra/sql/migrations/) ─────────
-- 002 discovered free-tier limits (parsed from provider response headers)
-- 003 per-key manual quota overrides (4 axes; win over discovered_* / defaults)
ALTER TABLE api_keys
  ADD COLUMN IF NOT EXISTS discovered_req_limit  BIGINT,
  ADD COLUMN IF NOT EXISTS discovered_tok_limit  BIGINT,
  ADD COLUMN IF NOT EXISTS limits_discovered_at  TIMESTAMP,
  ADD COLUMN IF NOT EXISTS manual_req_limit      BIGINT,
  ADD COLUMN IF NOT EXISTS manual_tok_limit      BIGINT,
  ADD COLUMN IF NOT EXISTS manual_tok_in_limit   BIGINT,
  ADD COLUMN IF NOT EXISTS manual_tok_out_limit  BIGINT;

-- 006 prompt-cache token columns on usage_log
ALTER TABLE usage_log
  ADD COLUMN IF NOT EXISTS cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS cache_write_tokens INTEGER NOT NULL DEFAULT 0;

-- 004 self-learned provider-level facts (size ceiling, etc.)
CREATE TABLE IF NOT EXISTS provider_observations (
  provider                   TEXT PRIMARY KEY,
  learned_max_request_tokens BIGINT,
  learned_at                 TIMESTAMP,
  sample_count               INTEGER NOT NULL DEFAULT 0
);

-- 005 plain btree on usage_log.created_at (created_at-only dashboard queries).
-- 007 index backing the per-project vending rate limit.
-- No CONCURRENTLY here: init runs against an empty DB (nothing to lock) and
-- CONCURRENTLY can't run inside the init transaction. The migration files use
-- CONCURRENTLY because they apply to a live, populated prod table.
CREATE INDEX IF NOT EXISTS ix_usage_created_at ON usage_log (created_at);
CREATE INDEX IF NOT EXISTS ix_leases_project_leased_at ON leases (project_id, leased_at);

-- 014 per-(key, model) cooldowns (one exhausted gemini model must not park the whole key)
CREATE TABLE IF NOT EXISTS api_key_model_cooldowns (
  api_key_id     BIGINT NOT NULL REFERENCES api_keys(id) ON DELETE CASCADE,
  model          VARCHAR(120) NOT NULL,
  cooldown_until TIMESTAMP NOT NULL,
  reason         VARCHAR(200),
  PRIMARY KEY (api_key_id, model)
);

-- Staged Vivix ledger (028); independent lifetime budgets, no public activation.
CREATE TABLE IF NOT EXISTS vivix_ledger_lock (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  version INTEGER NOT NULL DEFAULT 0
);
INSERT INTO vivix_ledger_lock(id, version) VALUES (1, 0) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS vivix_jobs (
  id VARCHAR(128) PRIMARY KEY,
  project_id VARCHAR(128) NOT NULL,
  account_id VARCHAR(128) NOT NULL,
  api_key_id BIGINT,
  version INTEGER NOT NULL,
  reserved_usd NUMERIC(24,8) NOT NULL CHECK (reserved_usd >= 0),
  settled_usd NUMERIC(24,8) NOT NULL CHECK (settled_usd >= 0),
  body JSON NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_vivix_jobs_project_id ON vivix_jobs(project_id);
CREATE INDEX IF NOT EXISTS ix_vivix_jobs_account_id ON vivix_jobs(account_id);
CREATE INDEX IF NOT EXISTS ix_vivix_jobs_api_key_id ON vivix_jobs(api_key_id);

-- 012 destructive-DDL guard (event trigger); see migrations/012_block_destructive_ddl.sql
DO $guard$
BEGIN
  IF NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) THEN
    RAISE NOTICE 'aibroker: not superuser, skipping destructive-DDL event trigger';
    RETURN;
  END IF;

  CREATE OR REPLACE FUNCTION aibroker_block_destructive_ddl() RETURNS event_trigger
  LANGUAGE plpgsql AS $fn$
  BEGIN
    IF coalesce(current_setting('aibroker.allow_destructive_ddl', true), '') <> 'on' THEN
      RAISE EXCEPTION '% blocked by aibroker guard: SET aibroker.allow_destructive_ddl = ''on'' in this session to proceed', tg_tag;
    END IF;
  END;
  $fn$;

  DROP EVENT TRIGGER IF EXISTS aibroker_block_destructive_ddl;
  CREATE EVENT TRIGGER aibroker_block_destructive_ddl
    ON ddl_command_start
    WHEN TAG IN ('DROP TABLE', 'DROP SCHEMA')
    EXECUTE FUNCTION aibroker_block_destructive_ddl();
END
$guard$;

-- 013 least-privilege app role grants; see migrations/013_app_role_grants.sql
DO $roles$
DECLARE
  app_role constant text := 'aibroker_app';
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = app_role) THEN
    RAISE NOTICE 'aibroker: role % missing, skipping app grants', app_role;
    RETURN;
  END IF;

  EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', app_role);
  EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I', app_role);
  EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I', app_role);
  -- Tables/sequences the owner creates in FUTURE migrations inherit the same.
  EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I', app_role);
  EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO %I', app_role);
  -- Never let the app role create objects, even if PUBLIC has CREATE.
  EXECUTE format('REVOKE CREATE ON SCHEMA public FROM %I', app_role);
END
$roles$;

-- Drain old workers before deploying: legacy in-flight estimates have no identity.
-- No automatic expiry/deletion: unresolved holds require explicit reconciliation.
CREATE TABLE IF NOT EXISTS budget_ledger_lock (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  version INTEGER NOT NULL DEFAULT 0
);
INSERT INTO budget_ledger_lock(id, version) VALUES (1, 0) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS budget_reservations (
  id VARCHAR(36) PRIMARY KEY,
  api_key_id BIGINT NOT NULL,
  project_id BIGINT NOT NULL,
  amount NUMERIC(24,8) NOT NULL CHECK (amount > 0),
  day DATE NOT NULL,
  month DATE NOT NULL,
  debit_daily BOOLEAN NOT NULL,
  debit_monthly BOOLEAN NOT NULL,
  state VARCHAR(16) NOT NULL CHECK (state IN ('held', 'settled', 'released')),
  usage_id BIGINT,
  fingerprint VARCHAR(64)
);
CREATE INDEX IF NOT EXISTS ix_budget_reservations_api_key_id ON budget_reservations(api_key_id);
CREATE INDEX IF NOT EXISTS ix_budget_reservations_project_id ON budget_reservations(project_id);
CREATE INDEX IF NOT EXISTS ix_budget_reservations_state ON budget_reservations(state);

CREATE TABLE IF NOT EXISTS media_dispatch (
  job_id BIGINT PRIMARY KEY,
  project_id BIGINT NOT NULL,
  fingerprint VARCHAR(64) NOT NULL,
  phase VARCHAR(16) NOT NULL CHECK (phase IN ('prepared','submitting','submitted','settled','unknown')),
  claim TIMESTAMP,
  key_id BIGINT,
  account_id VARCHAR(255),
  key_fingerprint VARCHAR(64),
  reservation_id VARCHAR(36),
  model VARCHAR(200),
  provider_id VARCHAR(255),
  usage_id BIGINT
);
CREATE INDEX IF NOT EXISTS ix_media_dispatch_project_id ON media_dispatch(project_id);

-- Subscription worker login status and model discovery (migrations 027, 041 and 043).
CREATE TABLE IF NOT EXISTS agent_login_status (
    provider VARCHAR(32) NOT NULL,
    account_id VARCHAR(64) NOT NULL,
    logged_in BOOLEAN NOT NULL,
    email VARCHAR(320),
    plan VARCHAR(64),
    detail VARCHAR(200),
    checked_at TIMESTAMP NOT NULL,
    changed_at TIMESTAMP NOT NULL,
    model_discovery_at TIMESTAMP,
    model_discovery JSONB,
    quota_reading JSONB,
    PRIMARY KEY (provider, account_id)
);

-- Route queues (migrations 039-040, T1 §5): named queues of model steps; services/route_queues.py.
CREATE TABLE IF NOT EXISTS route_queues (
  name VARCHAR(64) PRIMARY KEY,
  kind VARCHAR(16) NOT NULL DEFAULT 'request_type',
  active_version INTEGER,
  owner_project_id BIGINT REFERENCES projects(id) ON DELETE SET NULL,
  created_at TIMESTAMP NOT NULL DEFAULT now(),
  CONSTRAINT ck_route_queues_kind CHECK (kind IN ('request_type', 'agent', 'system'))
);

CREATE TABLE IF NOT EXISTS route_queue_versions (
  name VARCHAR(64) NOT NULL REFERENCES route_queues(name) ON DELETE CASCADE,
  version INTEGER NOT NULL,
  status VARCHAR(16) NOT NULL DEFAULT 'draft',
  capability VARCHAR(30) NOT NULL,
  steps JSONB NOT NULL,
  deadline_ms INTEGER NOT NULL,
  hedge_after_ms INTEGER,
  max_concurrency INTEGER,
  budget_usd_day NUMERIC(12, 4),
  data_policy VARCHAR(16) NOT NULL DEFAULT 'personal_ok',
  json_required BOOLEAN NOT NULL DEFAULT FALSE,
  created_by VARCHAR(128),
  created_at TIMESTAMP NOT NULL DEFAULT now(),
  note TEXT,
  PRIMARY KEY (name, version),
  CONSTRAINT ck_route_queue_versions_status CHECK (status IN ('draft', 'active', 'retired')),
  CONSTRAINT ck_route_queue_versions_policy CHECK (data_policy IN ('personal_ok', 'no_personal')),
  CONSTRAINT ck_route_queue_versions_deadline CHECK (deadline_ms > 0),
  CONSTRAINT ck_route_queue_versions_concurrency CHECK (max_concurrency IS NULL OR max_concurrency > 0)
);

-- Models and OpenAI-compatible providers managed by the owner (migration 042); services/model_refresh.py.
CREATE TABLE IF NOT EXISTS broker_providers (
  name VARCHAR(40) PRIMARY KEY,
  base_url VARCHAR(300) NOT NULL,
  key_id BIGINT REFERENCES api_keys(id) ON DELETE SET NULL,
  created_at TIMESTAMP NOT NULL DEFAULT now(),
  updated_at TIMESTAMP NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS broker_models (
  id VARCHAR(160) PRIMARY KEY,
  provider VARCHAR(50) NOT NULL,
  source VARCHAR(8) NOT NULL DEFAULT 'owner',
  pricing VARCHAR(16) NOT NULL DEFAULT 'unknown',
  input_usd_per_mtok DOUBLE PRECISION,
  output_usd_per_mtok DOUBLE PRECISION,
  cache_read_usd_per_mtok DOUBLE PRECISION,
  usd_per_minute DOUBLE PRECISION,
  usd_per_kchar DOUBLE PRECISION,
  capabilities JSONB NOT NULL DEFAULT '[]',
  tools BOOLEAN,
  context_tokens INTEGER,
  enabled BOOLEAN NOT NULL DEFAULT FALSE,
  verified BOOLEAN NOT NULL DEFAULT FALSE,
  probe_status VARCHAR(8) NOT NULL DEFAULT 'never',
  probe_error VARCHAR(400),
  probed_at TIMESTAMP,
  note TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMP NOT NULL DEFAULT now(),
  updated_at TIMESTAMP NOT NULL DEFAULT now(),
  CONSTRAINT ck_broker_models_source CHECK (source IN ('code', 'owner', 'catalog')),
  CONSTRAINT ck_broker_models_probe CHECK (probe_status IN ('never', 'queued', 'running', 'ok', 'failed'))
);

-- 044 scope check of the subscription workers; see migrations/044_agent_run_may_start.sql
CREATE OR REPLACE FUNCTION public.agent_run_may_start(p_run_id bigint, p_queue text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
  SELECT coalesce((
    SELECT p.is_active
       AND jsonb_typeof(p.allowed_scopes) = 'array'
       AND p.allowed_scopes ?& CASE p_queue
             WHEN 'agent.office.nightly' THEN ARRAY['llm:agent', 'llm:chat']
             WHEN 'video.recognize' THEN ARRAY['llm:agent', 'llm:vision']
           END
      FROM public.agent_runs r
      JOIN public.deep_jobs j ON j.id = r.run_id AND j.project_id = r.project_id
      JOIN public.projects p ON p.id = r.project_id
     WHERE r.run_id = p_run_id AND r.outcome IS NULL AND j.status = 'running'
       AND j.request #>> '{client_job,route,queue}' = p_queue), false)
$fn$;
REVOKE ALL ON FUNCTION public.agent_run_may_start(bigint, text) FROM PUBLIC;
DO $grants$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aibroker_agent') THEN
    GRANT EXECUTE ON FUNCTION public.agent_run_may_start(bigint, text) TO aibroker_agent;
  END IF;
END
$grants$;
