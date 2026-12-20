-- Pause flags. Runs on plain Postgres 15+ and on Supabase.
-- No extensions. No ON DELETE CASCADE.
-- Does not depend on the engine or credential tables. Safe to apply alone or after them.
-- Only the server-side backend connection may touch these tables.
-- Browser roles must never read or write them.

CREATE TABLE pause_flags (
    scope text NOT NULL,
    user_id text NULL,
    paused boolean NOT NULL,
    reason_code text NOT NULL,
    changed_ms bigint NOT NULL,
    changed_by_kind text NOT NULL,
    changed_by_id text NULL,
    CONSTRAINT pause_flags_scope_allowed
        CHECK (scope IN ('GLOBAL', 'USER')),
    CONSTRAINT pause_flags_user_id_len
        CHECK (user_id IS NULL OR char_length(user_id) BETWEEN 1 AND 128),
    CONSTRAINT pause_flags_reason_code_shape
        CHECK (reason_code ~ '^[A-Z0-9_]{1,64}$'),
    CONSTRAINT pause_flags_changed_ms_nonneg CHECK (changed_ms >= 0),
    CONSTRAINT pause_flags_changed_by_kind_allowed
        CHECK (changed_by_kind IN ('USER', 'OPERATOR', 'SYSTEM')),
    CONSTRAINT pause_flags_changed_by_id_len
        CHECK (
            changed_by_id IS NULL
            OR char_length(changed_by_id) BETWEEN 1 AND 128
        ),
    CONSTRAINT pause_flags_scope_user CHECK (
        (scope = 'GLOBAL' AND user_id IS NULL)
        OR (
            scope = 'USER'
            AND user_id IS NOT NULL
            AND char_length(user_id) BETWEEN 1 AND 128
        )
    )
);

CREATE UNIQUE INDEX pause_flags_one_global_uidx
    ON pause_flags (scope)
    WHERE scope = 'GLOBAL';

CREATE UNIQUE INDEX pause_flags_one_user_uidx
    ON pause_flags (user_id)
    WHERE scope = 'USER';

CREATE TABLE pause_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    txid bigint NOT NULL DEFAULT txid_current(),
    occurred_ms bigint NOT NULL,
    scope text NOT NULL,
    user_id text NULL,
    paused boolean NOT NULL,
    reason_code text NOT NULL,
    actor_kind text NOT NULL,
    actor_id text NULL,
    CONSTRAINT pause_events_scope_allowed
        CHECK (scope IN ('GLOBAL', 'USER')),
    CONSTRAINT pause_events_user_id_len
        CHECK (user_id IS NULL OR char_length(user_id) BETWEEN 1 AND 128),
    CONSTRAINT pause_events_reason_code_shape
        CHECK (reason_code ~ '^[A-Z0-9_]{1,64}$'),
    CONSTRAINT pause_events_occurred_ms_nonneg CHECK (occurred_ms >= 0),
    CONSTRAINT pause_events_actor_kind_allowed
        CHECK (actor_kind IN ('USER', 'OPERATOR', 'SYSTEM')),
    CONSTRAINT pause_events_actor_id_len
        CHECK (actor_id IS NULL OR char_length(actor_id) BETWEEN 1 AND 128),
    CONSTRAINT pause_events_scope_user CHECK (
        (scope = 'GLOBAL' AND user_id IS NULL)
        OR (
            scope = 'USER'
            AND user_id IS NOT NULL
            AND char_length(user_id) BETWEEN 1 AND 128
        )
    )
);

COMMENT ON TABLE pause_flags IS
    'Global and per-user pause flags. Only the server-side backend connection may touch this table.';
COMMENT ON TABLE pause_events IS
    'Append-only pause audit log. Only the server-side backend connection may touch this table.';
COMMENT ON COLUMN pause_events.txid IS
    'Transaction id of the writer. The deferred trigger requires a matching row with txid = txid_current(), so a flag change cannot commit unless its event row was written in the same transaction.';

CREATE FUNCTION pause_flags_reject_delete()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'pause_flags delete is not allowed';
END;
$$;

CREATE FUNCTION pause_flags_reject_truncate()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'pause_flags truncate is not allowed';
END;
$$;

CREATE FUNCTION pause_flags_immutable_identity()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.scope IS DISTINCT FROM OLD.scope
       OR NEW.user_id IS DISTINCT FROM OLD.user_id THEN
        RAISE EXCEPTION 'pause_flags scope and user_id are immutable';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER pause_flags_immutable_identity
    BEFORE UPDATE ON pause_flags
    FOR EACH ROW
    EXECUTE FUNCTION pause_flags_immutable_identity();

CREATE TRIGGER pause_flags_no_delete
    BEFORE DELETE ON pause_flags
    FOR EACH ROW
    EXECUTE FUNCTION pause_flags_reject_delete();

CREATE TRIGGER pause_flags_no_truncate
    BEFORE TRUNCATE ON pause_flags
    FOR EACH STATEMENT
    EXECUTE FUNCTION pause_flags_reject_truncate();

CREATE FUNCTION pause_events_reject_mutation()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'pause_events is append-only: % is not allowed', TG_OP;
END;
$$;

CREATE TRIGGER pause_events_no_update
    BEFORE UPDATE ON pause_events
    FOR EACH ROW
    EXECUTE FUNCTION pause_events_reject_mutation();

CREATE TRIGGER pause_events_no_delete
    BEFORE DELETE ON pause_events
    FOR EACH ROW
    EXECUTE FUNCTION pause_events_reject_mutation();

CREATE TRIGGER pause_events_no_truncate
    BEFORE TRUNCATE ON pause_events
    FOR EACH STATEMENT
    EXECUTE FUNCTION pause_events_reject_mutation();

-- The event row must share this transaction id. A later transaction cannot
-- attach an old event to a new change, and a flag change cannot commit alone.
CREATE FUNCTION pause_flags_require_event()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pause_events
         WHERE scope = NEW.scope
           AND user_id IS NOT DISTINCT FROM NEW.user_id
           AND paused = NEW.paused
           AND txid = txid_current()
    ) THEN
        RAISE EXCEPTION 'pause_flags change requires a same-transaction event row';
    END IF;
    RETURN NEW;
END;
$$;

CREATE CONSTRAINT TRIGGER pause_flags_event_insert
    AFTER INSERT ON pause_flags
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    EXECUTE FUNCTION pause_flags_require_event();

CREATE CONSTRAINT TRIGGER pause_flags_event_update
    AFTER UPDATE ON pause_flags
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    WHEN (
        OLD.paused IS DISTINCT FROM NEW.paused
        OR OLD.reason_code IS DISTINCT FROM NEW.reason_code
    )
    EXECUTE FUNCTION pause_flags_require_event();

ALTER TABLE pause_flags ENABLE ROW LEVEL SECURITY;
ALTER TABLE pause_events ENABLE ROW LEVEL SECURITY;

-- Default deny: RLS is on and no policies are created.
-- anon and authenticated exist on Supabase and are absent on plain Postgres.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON TABLE pause_flags, pause_events FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON TABLE pause_flags, pause_events FROM authenticated;
    END IF;
END;
$$;

INSERT INTO pause_flags (
    scope, user_id, paused, reason_code, changed_ms, changed_by_kind, changed_by_id
) VALUES (
    'GLOBAL', NULL, false, 'INITIAL', 0, 'SYSTEM', NULL
);

INSERT INTO pause_events (
    occurred_ms, scope, user_id, paused, reason_code, actor_kind, actor_id
) VALUES (
    0, 'GLOBAL', NULL, false, 'INITIAL', 'SYSTEM', NULL
);
