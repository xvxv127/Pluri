-- Security outbox schema. Runs on plain Postgres 15+ and on Supabase.
-- No extensions. No ON DELETE CASCADE.
-- Adds indexes on credential_audit and engine_legs. Apply after
-- 20261220120000_credentials_schema.sql and 20261219154000_engine_schema.sql.
-- Only the server-side backend connection may touch these tables.
-- Browser roles must never read or write them.

CREATE TABLE security_outbox (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind text NOT NULL,
    dedupe_key text NOT NULL,
    user_id text NOT NULL,
    payload_kind text NOT NULL,
    severity text NULL,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    status text NOT NULL,
    attempts int NOT NULL DEFAULT 0,
    created_ms bigint NOT NULL,
    next_attempt_ms bigint NOT NULL,
    sent_ms bigint NULL,
    -- kind is NOTICE or ALERT only.
    CONSTRAINT security_outbox_kind_allowed
        CHECK (kind IN ('NOTICE', 'ALERT')),
    -- The same notice can never be stored twice.
    CONSTRAINT security_outbox_dedupe_key_key UNIQUE (dedupe_key),
    CONSTRAINT security_outbox_dedupe_key_len
        CHECK (char_length(dedupe_key) BETWEEN 1 AND 256),
    -- SYSTEM is allowed for system alerts. Other user_id values follow
    -- the same length rule as the rest of the store.
    CONSTRAINT security_outbox_user_id_len
        CHECK (char_length(user_id) BETWEEN 1 AND 128),
    -- payload_kind is a short fixed word such as AGENT_EXPIRING_SOON.
    CONSTRAINT security_outbox_payload_kind_shape
        CHECK (payload_kind ~ '^[A-Z][A-Z0-9_]{0,63}$'),
    -- severity is null, or LOW / MEDIUM / HIGH. Alerts carry a severity.
    CONSTRAINT security_outbox_severity_allowed
        CHECK (severity IS NULL OR severity IN ('LOW', 'MEDIUM', 'HIGH')),
    CONSTRAINT security_outbox_alert_has_severity
        CHECK (kind <> 'ALERT' OR severity IS NOT NULL),
    CONSTRAINT security_outbox_notice_has_no_severity
        CHECK (kind <> 'NOTICE' OR severity IS NULL),
    -- detail is a JSON object of at most 2048 bytes.
    -- Allowed keys only: days_left, window_s, count.
    -- detail never holds keys, addresses, ids of exchange accounts,
    -- tokens, emails, or error texts.
    CONSTRAINT security_outbox_detail_shape
        CHECK (
            jsonb_typeof(detail) = 'object'
            AND octet_length(detail::text) <= 2048
            AND (detail - ARRAY['days_left', 'window_s', 'count']::text[])
                = '{}'::jsonb
            AND (
                NOT (detail ? 'days_left')
                OR jsonb_typeof(detail->'days_left') = 'number'
            )
            AND (
                NOT (detail ? 'window_s')
                OR jsonb_typeof(detail->'window_s') = 'number'
            )
            AND (
                NOT (detail ? 'count')
                OR jsonb_typeof(detail->'count') = 'number'
            )
        ),
    -- status is PENDING, SENT, or FAILED only.
    CONSTRAINT security_outbox_status_allowed
        CHECK (status IN ('PENDING', 'SENT', 'FAILED')),
    CONSTRAINT security_outbox_attempts_nonneg CHECK (attempts >= 0),
    CONSTRAINT security_outbox_created_ms_nonneg CHECK (created_ms >= 0),
    CONSTRAINT security_outbox_next_attempt_ms_nonneg CHECK (next_attempt_ms >= 0),
    CONSTRAINT security_outbox_sent_ms_nonneg
        CHECK (sent_ms IS NULL OR sent_ms >= 0),
    -- sent_ms is set if and only if status is SENT.
    CONSTRAINT security_outbox_sent_ms_iff
        CHECK ((sent_ms IS NOT NULL) = (status = 'SENT'))
);

-- The sender reads due PENDING rows by next_attempt_ms.
CREATE INDEX security_outbox_pending_next_attempt_idx
    ON security_outbox (next_attempt_ms)
    WHERE status = 'PENDING';

-- Window scans on the audit log (audit_counts filters occurred_ms >= since).
CREATE INDEX credential_audit_occurred_ms_idx
    ON credential_audit (occurred_ms);

-- Inflight open-leg lookup: filter exchange_code, account_ref, and the
-- three inflight statuses, then sort by leg_id.
CREATE INDEX engine_legs_inflight_open_idx
    ON engine_legs (exchange_code, account_ref, leg_id)
    WHERE status IN ('SENDING', 'UNCLEAR', 'NEEDS_REVIEW');

COMMENT ON TABLE security_outbox IS
    'Pending security notices and alerts. Only the server-side backend connection may touch this table.';
COMMENT ON COLUMN security_outbox.dedupe_key IS
    'Unique key for one notice. The same notice can never be stored twice.';
COMMENT ON COLUMN security_outbox.user_id IS
    'Pluri user id, or SYSTEM for a system alert.';
COMMENT ON COLUMN security_outbox.detail IS
    'Allowlisted numbers only: days_left, window_s, count. Never keys, addresses, exchange-account ids, tokens, emails, or error texts.';
COMMENT ON COLUMN security_outbox.sent_ms IS
    'Set if and only if status is SENT.';

-- New rows start PENDING, with no send yet.
CREATE FUNCTION security_outbox_before_insert()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.status <> 'PENDING' OR NEW.attempts <> 0 OR NEW.sent_ms IS NOT NULL THEN
        RAISE EXCEPTION 'security_outbox insert must be a PENDING row with attempts 0 and no sent_ms';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER security_outbox_before_insert
    BEFORE INSERT ON security_outbox
    FOR EACH ROW
    EXECUTE FUNCTION security_outbox_before_insert();

-- DELETE is blocked. A future retention job will need this block to allow
-- an explicit retention role. Proposed role: security_outbox_retention.
-- Grant that role DELETE on security_outbox only, and give it LOGIN
-- through the backend admin, the same way other server-side roles are
-- granted. Then a later migration may let that role delete SENT rows
-- older than 90 days. This file does not create the role, does not GRANT,
-- and does not open the delete block. SENT rows older than 90 days may
-- be deleted by that future retention job only.
CREATE FUNCTION security_outbox_reject_delete()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'security_outbox delete is not allowed';
END;
$$;

CREATE FUNCTION security_outbox_reject_truncate()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'security_outbox truncate is not allowed';
END;
$$;

-- Only status, attempts, next_attempt_ms, and sent_ms may change.
-- Allowed status moves: PENDING to SENT, PENDING to FAILED,
-- FAILED to PENDING (a retry), FAILED to SENT. SENT rows are fully
-- immutable: a SENT row cannot be changed at all.
CREATE FUNCTION security_outbox_guard_update()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF OLD.status = 'SENT' THEN
        RAISE EXCEPTION 'security_outbox sent rows are immutable';
    END IF;
    IF NEW.id IS DISTINCT FROM OLD.id
       OR NEW.kind IS DISTINCT FROM OLD.kind
       OR NEW.dedupe_key IS DISTINCT FROM OLD.dedupe_key
       OR NEW.user_id IS DISTINCT FROM OLD.user_id
       OR NEW.payload_kind IS DISTINCT FROM OLD.payload_kind
       OR NEW.severity IS DISTINCT FROM OLD.severity
       OR NEW.detail IS DISTINCT FROM OLD.detail
       OR NEW.created_ms IS DISTINCT FROM OLD.created_ms THEN
        RAISE EXCEPTION 'security_outbox identity columns are immutable';
    END IF;
    IF NEW.attempts < OLD.attempts THEN
        RAISE EXCEPTION 'security_outbox attempts may only increase';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status THEN
        IF NOT (
            (OLD.status = 'PENDING' AND NEW.status IN ('SENT', 'FAILED'))
            OR (OLD.status = 'FAILED' AND NEW.status IN ('PENDING', 'SENT'))
        ) THEN
            RAISE EXCEPTION 'security_outbox status transition is not allowed';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER security_outbox_guard_update
    BEFORE UPDATE ON security_outbox
    FOR EACH ROW
    EXECUTE FUNCTION security_outbox_guard_update();

CREATE TRIGGER security_outbox_no_delete
    BEFORE DELETE ON security_outbox
    FOR EACH ROW
    EXECUTE FUNCTION security_outbox_reject_delete();

CREATE TRIGGER security_outbox_no_truncate
    BEFORE TRUNCATE ON security_outbox
    FOR EACH STATEMENT
    EXECUTE FUNCTION security_outbox_reject_truncate();

ALTER TABLE security_outbox ENABLE ROW LEVEL SECURITY;

-- Default deny: RLS is on and no policies are created.
-- anon and authenticated exist on Supabase and are absent on plain Postgres.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON TABLE security_outbox FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON TABLE security_outbox FROM authenticated;
    END IF;
END;
$$;
