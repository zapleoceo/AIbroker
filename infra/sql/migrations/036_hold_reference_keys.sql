-- Additive. Run before enabling confirmations. No raw reference lives in this table.
-- Preserve keys for any still-visible confirmations from pre-release builds.
SET lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS hold_reference_keys (
    digest VARCHAR(64) PRIMARY KEY
);
INSERT INTO hold_reference_keys (digest)
SELECT encode(sha256(convert_to(lower(btrim(target)), 'UTF8')), 'hex')
FROM audit_log WHERE action IN ('hold.charge', 'hold.refund') AND target IS NOT NULL
ON CONFLICT (digest) DO NOTHING;
RESET lock_timeout;
