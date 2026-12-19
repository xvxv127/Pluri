-- Engine storage schema. Runs on plain Postgres 15+ and on Supabase.
-- No extensions. No ON DELETE CASCADE.
-- Only the server-side backend connection may touch these tables.
-- Browser roles must never read or write them.

CREATE TABLE engine_actions (
    user_id text NOT NULL,
    request_id uuid NOT NULL,
    kind text NOT NULL,
    request_fingerprint text NOT NULL,
    created_ms bigint NOT NULL,
    PRIMARY KEY (user_id, request_id),
    CONSTRAINT engine_actions_user_id_len
        CHECK (char_length(user_id) BETWEEN 1 AND 128),
    CONSTRAINT engine_actions_kind_len
        CHECK (char_length(kind) BETWEEN 1 AND 128),
    CONSTRAINT engine_actions_fingerprint_len
        CHECK (char_length(request_fingerprint) BETWEEN 1 AND 128),
    CONSTRAINT engine_actions_created_ms_nonneg
        CHECK (created_ms >= 0)
);

CREATE TABLE engine_legs (
    leg_id uuid PRIMARY KEY,
    user_id text NOT NULL,
    request_id uuid NOT NULL,
    account_ref text NOT NULL,
    exchange_code text NOT NULL,
    status text NOT NULL,
    version bigint NOT NULL,
    last_sequence bigint NOT NULL,
    last_attempt_state text NULL,
    position smallint NOT NULL,
    leg jsonb NOT NULL,
    initial_leg jsonb NOT NULL,
    CONSTRAINT engine_legs_action_fk
        FOREIGN KEY (user_id, request_id)
        REFERENCES engine_actions (user_id, request_id)
        ON DELETE RESTRICT,
    CONSTRAINT engine_legs_status_allowed
        CHECK (status IN (
            'PENDING',
            'SKIPPED_INVALID',
            'SENDING',
            'OPEN',
            'PARTIALLY_FILLED',
            'FILLED',
            'REJECTED',
            'UNCLEAR',
            'NOT_PLACED',
            'CANCELLED',
            'FAILED_NOT_SENT',
            'NEEDS_REVIEW'
        )),
    CONSTRAINT engine_legs_attempt_state_allowed
        CHECK (
            last_attempt_state IS NULL
            OR last_attempt_state IN (
                'SENDING',
                'PLACED',
                'REJECTED',
                'UNCLEAR',
                'NOT_PLACED',
                'NOT_SENT'
            )
        ),
    CONSTRAINT engine_legs_version_nonneg CHECK (version >= 0),
    CONSTRAINT engine_legs_last_sequence_nonneg CHECK (last_sequence >= 0),
    CONSTRAINT engine_legs_position_nonneg CHECK (position >= 0),
    CONSTRAINT engine_legs_action_position_key UNIQUE (user_id, request_id, position),
    -- Keys match leg_to_payload / Leg.model_dump(mode="json"). Missing keys fail.
    CONSTRAINT engine_legs_payload_status
        CHECK (leg ? 'status' AND leg->>'status' = status),
    CONSTRAINT engine_legs_payload_version
        CHECK (leg ? 'version' AND (leg->>'version')::bigint = version),
    CONSTRAINT engine_legs_payload_last_sequence
        CHECK (leg ? 'last_sequence' AND (leg->>'last_sequence')::bigint = last_sequence),
    CONSTRAINT engine_legs_payload_leg_id
        CHECK (leg ? 'leg_id' AND leg->>'leg_id' = leg_id::text),
    CONSTRAINT engine_legs_payload_request_id
        CHECK (leg ? 'request_id' AND leg->>'request_id' = request_id::text),
    CONSTRAINT engine_legs_payload_account_ref
        CHECK (leg ? 'account_ref' AND leg->>'account_ref' = account_ref),
    CONSTRAINT engine_legs_payload_exchange_code
        CHECK (leg ? 'exchange_code' AND leg->>'exchange_code' = exchange_code),
    CONSTRAINT engine_legs_payload_attempt_state
        CHECK (
            leg ? 'attempts'
            AND jsonb_typeof(leg->'attempts') = 'array'
            AND last_attempt_state IS NOT DISTINCT FROM (leg->'attempts'->-1->>'state')
        )
);

CREATE INDEX engine_legs_user_request_idx
    ON engine_legs (user_id, request_id);

CREATE INDEX engine_legs_open_attempt_idx
    ON engine_legs (leg_id)
    WHERE last_attempt_state IN ('SENDING', 'UNCLEAR');

CREATE TABLE engine_events (
    leg_id uuid NOT NULL,
    sequence bigint NOT NULL,
    event_type text NOT NULL,
    payload jsonb NOT NULL,
    recorded_ms bigint NOT NULL,
    resulting_status text NOT NULL,
    resulting_version bigint NOT NULL,
    PRIMARY KEY (leg_id, sequence),
    CONSTRAINT engine_events_leg_fk
        FOREIGN KEY (leg_id)
        REFERENCES engine_legs (leg_id)
        ON DELETE RESTRICT,
    CONSTRAINT engine_events_sequence_positive CHECK (sequence >= 1),
    CONSTRAINT engine_events_status_allowed
        CHECK (resulting_status IN (
            'PENDING',
            'SKIPPED_INVALID',
            'SENDING',
            'OPEN',
            'PARTIALLY_FILLED',
            'FILLED',
            'REJECTED',
            'UNCLEAR',
            'NOT_PLACED',
            'CANCELLED',
            'FAILED_NOT_SENT',
            'NEEDS_REVIEW'
        )),
    CONSTRAINT engine_events_recorded_ms_nonneg CHECK (recorded_ms >= 0),
    CONSTRAINT engine_events_resulting_version_nonneg CHECK (resulting_version >= 0)
);

COMMENT ON TABLE engine_actions IS
    'Immutable engine action records. Only the server-side backend connection may touch this table.';
COMMENT ON TABLE engine_legs IS
    'Current engine legs. Only the server-side backend connection may touch this table.';
COMMENT ON TABLE engine_events IS
    'Append-only engine event log. Only the server-side backend connection may touch this table.';

CREATE FUNCTION engine_reject_events_mutation()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'engine_events is append-only: % is not allowed', TG_OP;
END;
$$;

CREATE TRIGGER engine_events_no_update
    BEFORE UPDATE ON engine_events
    FOR EACH ROW
    EXECUTE FUNCTION engine_reject_events_mutation();

CREATE TRIGGER engine_events_no_delete
    BEFORE DELETE ON engine_events
    FOR EACH ROW
    EXECUTE FUNCTION engine_reject_events_mutation();

CREATE TRIGGER engine_events_no_truncate
    BEFORE TRUNCATE ON engine_events
    FOR EACH STATEMENT
    EXECUTE FUNCTION engine_reject_events_mutation();

CREATE FUNCTION engine_events_before_insert()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    expected bigint;
BEGIN
    SELECT COALESCE(MAX(sequence), 0) + 1
      INTO expected
      FROM engine_events
     WHERE leg_id = NEW.leg_id;
    IF NEW.sequence <> expected THEN
        RAISE EXCEPTION
            'engine_events sequence must be the next number with no gaps';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER engine_events_before_insert
    BEFORE INSERT ON engine_events
    FOR EACH ROW
    EXECUTE FUNCTION engine_events_before_insert();

CREATE FUNCTION engine_events_require_leg_sequence()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    leg_sequence bigint;
BEGIN
    SELECT last_sequence
      INTO leg_sequence
      FROM engine_legs
     WHERE leg_id = NEW.leg_id;
    IF leg_sequence IS NULL OR leg_sequence < NEW.sequence THEN
        RAISE EXCEPTION
            'engine_events sequence cannot go beyond the committed leg';
    END IF;
    RETURN NEW;
END;
$$;

CREATE CONSTRAINT TRIGGER engine_events_leg_sequence
    AFTER INSERT ON engine_events
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    EXECUTE FUNCTION engine_events_require_leg_sequence();

CREATE FUNCTION engine_reject_legs_delete()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'engine_legs rows cannot be deleted or truncated: % is not allowed', TG_OP;
END;
$$;

CREATE FUNCTION engine_legs_before_insert()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.status <> 'PENDING'
        OR NEW.version <> 0
        OR NEW.last_sequence <> 0
        OR NEW.last_attempt_state IS NOT NULL
        OR NEW.leg IS DISTINCT FROM NEW.initial_leg
    THEN
        RAISE EXCEPTION 'engine_legs insert must be a fresh PENDING leg';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER engine_legs_before_insert
    BEFORE INSERT ON engine_legs
    FOR EACH ROW
    EXECUTE FUNCTION engine_legs_before_insert();

CREATE FUNCTION engine_legs_before_update()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.leg_id IS DISTINCT FROM OLD.leg_id
        OR NEW.user_id IS DISTINCT FROM OLD.user_id
        OR NEW.request_id IS DISTINCT FROM OLD.request_id
        OR NEW.account_ref IS DISTINCT FROM OLD.account_ref
        OR NEW.exchange_code IS DISTINCT FROM OLD.exchange_code
        OR NEW.position IS DISTINCT FROM OLD.position
        OR NEW.initial_leg IS DISTINCT FROM OLD.initial_leg
    THEN
        RAISE EXCEPTION 'engine_legs immutable columns cannot change';
    END IF;
    IF NEW.last_sequence <> OLD.last_sequence + 1
        OR NEW.version <> OLD.version + 1
    THEN
        RAISE EXCEPTION
            'engine_legs update must advance last_sequence and version by exactly 1';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER engine_legs_before_update
    BEFORE UPDATE ON engine_legs
    FOR EACH ROW
    EXECUTE FUNCTION engine_legs_before_update();

CREATE TRIGGER engine_legs_no_delete
    BEFORE DELETE ON engine_legs
    FOR EACH ROW
    EXECUTE FUNCTION engine_reject_legs_delete();

CREATE TRIGGER engine_legs_no_truncate
    BEFORE TRUNCATE ON engine_legs
    FOR EACH STATEMENT
    EXECUTE FUNCTION engine_reject_legs_delete();

CREATE FUNCTION engine_reject_actions_mutation()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'engine_actions is immutable: % is not allowed', TG_OP;
END;
$$;

CREATE TRIGGER engine_actions_no_update
    BEFORE UPDATE ON engine_actions
    FOR EACH ROW
    EXECUTE FUNCTION engine_reject_actions_mutation();

CREATE TRIGGER engine_actions_no_delete
    BEFORE DELETE ON engine_actions
    FOR EACH ROW
    EXECUTE FUNCTION engine_reject_actions_mutation();

CREATE TRIGGER engine_actions_no_truncate
    BEFORE TRUNCATE ON engine_actions
    FOR EACH STATEMENT
    EXECUTE FUNCTION engine_reject_actions_mutation();

-- At commit, a stored leg with last_sequence > 0 must equal the end of its log.
CREATE FUNCTION engine_legs_require_matching_event()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.last_sequence > 0 THEN
        IF NOT EXISTS (
            SELECT 1
            FROM engine_events
            WHERE leg_id = NEW.leg_id
              AND sequence = NEW.last_sequence
              AND resulting_version = NEW.version
              AND resulting_status = NEW.status
        ) THEN
            RAISE EXCEPTION
                'engine_legs row must match the engine_events row at last_sequence';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE CONSTRAINT TRIGGER engine_legs_log_matches
    AFTER INSERT OR UPDATE ON engine_legs
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    EXECUTE FUNCTION engine_legs_require_matching_event();

ALTER TABLE engine_actions ENABLE ROW LEVEL SECURITY;
ALTER TABLE engine_legs ENABLE ROW LEVEL SECURITY;
ALTER TABLE engine_events ENABLE ROW LEVEL SECURITY;

-- Default deny: RLS is on and no policies are created.
-- anon and authenticated exist on Supabase and are absent on plain Postgres.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON TABLE engine_actions, engine_legs, engine_events FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON TABLE engine_actions, engine_legs, engine_events FROM authenticated;
    END IF;
END;
$$;
