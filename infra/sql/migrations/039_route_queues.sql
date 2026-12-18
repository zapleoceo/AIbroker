-- Route queues (039): named queues of model steps (Office redesign T1 §5, part B1).
-- A queue is a name plus the pointer to its active version; the steps live in
-- route_queue_versions (040). Additive: a new table nobody else reads.
-- kind: request_type | agent | system. System queues (chat-fast, chat-smart) need no row:
-- without an active version the broker runs the built-in one (= today's capability chain).
--
-- Order: apply 039 then 040 BEFORE deploying the code that reads them (services/route_queues.py
-- fails open to the built-in system queues when the tables are missing, but `queue=` for a
-- non-system queue would then answer 404). Run with
--   docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
--     < /var/www/aibroker/infra/sql/migrations/039_route_queues.sql
--
-- Idempotent. Rollback: deploy the previous code; the table can stay.
SET lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS route_queues (
  name VARCHAR(64) PRIMARY KEY,
  kind VARCHAR(16) NOT NULL DEFAULT 'request_type',
  active_version INTEGER,
  owner_project_id BIGINT REFERENCES projects(id) ON DELETE SET NULL,
  created_at TIMESTAMP NOT NULL DEFAULT now(),
  CONSTRAINT ck_route_queues_kind CHECK (kind IN ('request_type', 'agent', 'system'))
);
RESET lock_timeout;
