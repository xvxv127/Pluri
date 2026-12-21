-- Watch cursor and alert schema. Runs on plain Postgres 15+ and on Supabase.
-- No extensions. No ON DELETE CASCADE.
-- Does not depend on the engine, credential, or pause tables. Safe to apply alone or after them.
-- Only the server-side backend connection may touch these tables.
-- Browser roles must never read or write them.

CREATE TABLE watch_cursors (
    account_ref text NOT NULL,
    watcher text NOT NULL,
    state jsonb NOT NULL,
    state_version int NOT NULL,
    row_version bigint NOT NULL,
    updated_ms bigint NOT NULL,
    CONSTRAINT watch_cursors_pkey PRIMARY KEY (account_ref, watcher),
    CONSTRAINT watch_cursors_account_ref_len
        CHECK (char_length(account_ref) BETWEEN 1 AND 128),
    CONSTRAINT watch_cursors_watcher_allowed
        CHECK (watcher IN ('LEDGER', 'AGENTS', 'STAKING', 'VAULTS')),
    CONSTRAINT watch_cursors_state_object
        CHECK (
            jsonb_typeof(state) = 'object'
            AND octet_length(state::text) <= 200000
        ),
    CONSTRAINT watch_cursors_state_version_min CHECK (state_version >= 1),
    CONSTRAINT watch_cursors_row_version_nonneg CHECK (row_version >= 0),
    CONSTRAINT watch_cursors_updated_ms_nonneg CHECK (updated_ms >= 0)
);

CREATE TABLE watch_alerts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_ref text NOT NULL,
    kind text NOT NULL,
    severity text NOT NULL,
    event_time_ms bigint NOT NULL,
    event_key text NOT NULL,
    created_ms bigint NOT NULL,
    delivered_ms bigint NULL,
    attempts int NOT NULL DEFAULT 0,
    last_attempt_ms bigint NULL,
    CONSTRAINT watch_alerts_account_ref_len
        CHECK (char_length(account_ref) BETWEEN 1 AND 128),
    CONSTRAINT watch_alerts_kind_shape
        CHECK (kind ~ '^[A-Z0-9_]{1,64}$'),
    CONSTRAINT watch_alerts_severity_allowed
        CHECK (severity IN ('HIGH', 'MEDIUM', 'LOW')),
    CONSTRAINT watch_alerts_event_time_ms_nonneg CHECK (event_time_ms >= 0),
    CONSTRAINT watch_alerts_event_key_shape
        CHECK (event_key ~ '^[0-9a-f]{64}$'),
    CONSTRAINT watch_alerts_created_ms_nonneg CHECK (created_ms >= 0),
    CONSTRAINT watch_alerts_delivered_ms_nonneg
        CHECK (delivered_ms IS NULL OR delivered_ms >= 0),
    CONSTRAINT watch_alerts_attempts_nonneg CHECK (attempts >= 0),
    CONSTRAINT watch_alerts_last_attempt_ms_nonneg
        CHECK (last_attempt_ms IS NULL OR last_attempt_ms >= 0),
    CONSTRAINT watch_alerts_account_event_key_uidx UNIQUE (account_ref, event_key)
);

CREATE INDEX watch_alerts_undelivered_idx
    ON watch_alerts (created_ms, id)
    WHERE delivered_ms IS NULL;

COMMENT ON TABLE watch_cursors IS
    'Watcher cursor state. Only the server-side backend connection may touch this table.';
COMMENT ON TABLE watch_alerts IS
    'Append-only alert log and delivery outbox. Only the server-side backend connection may touch this table.';
COMMENT ON COLUMN watch_alerts.event_key IS
    'SHA-256 digest, carries no readable content';

CREATE FUNCTION watch_cursors_reject_delete()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'watch_cursors delete is not allowed';
END;
$$;

CREATE FUNCTION watch_cursors_reject_truncate()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'watch_cursors truncate is not allowed';
END;
$$;

CREATE FUNCTION watch_cursors_guard_update()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.account_ref IS DISTINCT FROM OLD.account_ref
       OR NEW.watcher IS DISTINCT FROM OLD.watcher THEN
        RAISE EXCEPTION 'watch_cursors account_ref and watcher are immutable';
    END IF;
    IF NEW.row_version <> OLD.row_version + 1 THEN
        RAISE EXCEPTION 'watch_cursors row_version must increase by 1';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER watch_cursors_guard_update
    BEFORE UPDATE ON watch_cursors
    FOR EACH ROW
    EXECUTE FUNCTION watch_cursors_guard_update();

CREATE TRIGGER watch_cursors_no_delete
    BEFORE DELETE ON watch_cursors
    FOR EACH ROW
    EXECUTE FUNCTION watch_cursors_reject_delete();

CREATE TRIGGER watch_cursors_no_truncate
    BEFORE TRUNCATE ON watch_cursors
    FOR EACH STATEMENT
    EXECUTE FUNCTION watch_cursors_reject_truncate();

CREATE FUNCTION watch_alerts_reject_delete()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'watch_alerts delete is not allowed';
END;
$$;

CREATE FUNCTION watch_alerts_reject_truncate()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'watch_alerts truncate is not allowed';
END;
$$;

CREATE FUNCTION watch_alerts_guard_update()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id
       OR NEW.account_ref IS DISTINCT FROM OLD.account_ref
       OR NEW.kind IS DISTINCT FROM OLD.kind
       OR NEW.severity IS DISTINCT FROM OLD.severity
       OR NEW.event_time_ms IS DISTINCT FROM OLD.event_time_ms
       OR NEW.event_key IS DISTINCT FROM OLD.event_key
       OR NEW.created_ms IS DISTINCT FROM OLD.created_ms THEN
        RAISE EXCEPTION 'watch_alerts identity columns are immutable';
    END IF;
    IF NEW.attempts < OLD.attempts THEN
        RAISE EXCEPTION 'watch_alerts attempts may only increase';
    END IF;
    IF OLD.delivered_ms IS NOT NULL
       AND NEW.delivered_ms IS DISTINCT FROM OLD.delivered_ms THEN
        RAISE EXCEPTION 'watch_alerts delivered_ms may be set only once';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER watch_alerts_guard_update
    BEFORE UPDATE ON watch_alerts
    FOR EACH ROW
    EXECUTE FUNCTION watch_alerts_guard_update();

CREATE TRIGGER watch_alerts_no_delete
    BEFORE DELETE ON watch_alerts
    FOR EACH ROW
    EXECUTE FUNCTION watch_alerts_reject_delete();

CREATE TRIGGER watch_alerts_no_truncate
    BEFORE TRUNCATE ON watch_alerts
    FOR EACH STATEMENT
    EXECUTE FUNCTION watch_alerts_reject_truncate();

ALTER TABLE watch_cursors ENABLE ROW LEVEL SECURITY;
ALTER TABLE watch_alerts ENABLE ROW LEVEL SECURITY;

-- Default deny: RLS is on and no policies are created.
-- anon and authenticated exist on Supabase and are absent on plain Postgres.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON TABLE watch_cursors, watch_alerts FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON TABLE watch_cursors, watch_alerts FROM authenticated;
    END IF;
END;
$$;
