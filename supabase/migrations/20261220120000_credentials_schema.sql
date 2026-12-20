-- Credential storage schema. Runs on plain Postgres 15+ and on Supabase.
-- No extensions. No ON DELETE CASCADE.
-- Does not depend on the engine tables. Safe to apply alone or after them.
-- Only the server-side backend connection may touch these tables.
-- Browser roles must never read or write them.
-- Pause-flag tables are not in this file. K1 adds those later.

CREATE TABLE exchange_accounts (
    account_id uuid PRIMARY KEY,
    user_id text NOT NULL,
    account_ref text NOT NULL,
    exchange_code text NOT NULL,
    external_account_ref text NOT NULL,
    environment text NOT NULL,
    status text NOT NULL,
    label text NULL,
    created_ms bigint NOT NULL,
    updated_ms bigint NOT NULL,
    CONSTRAINT exchange_accounts_user_id_len
        CHECK (char_length(user_id) BETWEEN 1 AND 128),
    CONSTRAINT exchange_accounts_account_ref_len
        CHECK (char_length(account_ref) BETWEEN 1 AND 128),
    CONSTRAINT exchange_accounts_exchange_code_len
        CHECK (char_length(exchange_code) BETWEEN 1 AND 64),
    CONSTRAINT exchange_accounts_external_ref_len
        CHECK (char_length(external_account_ref) BETWEEN 1 AND 128),
    CONSTRAINT exchange_accounts_environment_allowed
        CHECK (environment IN ('TESTNET', 'LIVE')),
    CONSTRAINT exchange_accounts_status_allowed
        CHECK (status IN (
            'CONNECTING',
            'ACTIVE',
            'DEGRADED',
            'AUTH_FAILED',
            'AGENT_EXPIRED',
            'DISCONNECTED'
        )),
    CONSTRAINT exchange_accounts_label_len
        CHECK (label IS NULL OR char_length(label) BETWEEN 1 AND 64),
    CONSTRAINT exchange_accounts_created_ms_nonneg CHECK (created_ms >= 0),
    CONSTRAINT exchange_accounts_updated_ms_nonneg CHECK (updated_ms >= 0),
    CONSTRAINT exchange_accounts_user_ref_key UNIQUE (user_id, account_ref),
    CONSTRAINT exchange_accounts_context_key
        UNIQUE (account_id, user_id, exchange_code, environment)
);

-- A DISCONNECTED account does not hold the venue slot. A dead or abandoned
-- paste must not block the real owner. Live rows stay unique.
CREATE UNIQUE INDEX exchange_accounts_venue_slot_uidx
    ON exchange_accounts (exchange_code, external_account_ref)
    WHERE status <> 'DISCONNECTED';

CREATE TABLE exchange_credentials (
    id uuid PRIMARY KEY,
    user_id text NOT NULL,
    account_id uuid NOT NULL,
    exchange_code text NOT NULL,
    environment text NOT NULL,
    schema_name text NOT NULL,
    schema_version integer NOT NULL,
    credential_version integer NOT NULL,
    ciphertext bytea NOT NULL,
    nonce bytea NOT NULL,
    wrapped_dek bytea NULL,
    master_key_id text NOT NULL,
    master_key_version integer NOT NULL,
    fingerprint text NOT NULL,
    status text NOT NULL,
    agent_valid_until_ms bigint NULL,
    created_ms bigint NOT NULL,
    updated_ms bigint NOT NULL,
    activated_ms bigint NULL,
    last_used_ms bigint NULL,
    revoked_ms bigint NULL,
    CONSTRAINT exchange_credentials_account_fk
        FOREIGN KEY (account_id, user_id, exchange_code, environment)
        REFERENCES exchange_accounts (account_id, user_id, exchange_code, environment)
        ON DELETE RESTRICT,
    CONSTRAINT exchange_credentials_user_id_len
        CHECK (char_length(user_id) BETWEEN 1 AND 128),
    CONSTRAINT exchange_credentials_exchange_code_len
        CHECK (char_length(exchange_code) BETWEEN 1 AND 64),
    CONSTRAINT exchange_credentials_environment_allowed
        CHECK (environment IN ('TESTNET', 'LIVE')),
    CONSTRAINT exchange_credentials_schema_name_len
        CHECK (char_length(schema_name) BETWEEN 1 AND 64),
    CONSTRAINT exchange_credentials_schema_version_min CHECK (schema_version >= 1),
    CONSTRAINT exchange_credentials_credential_version_min CHECK (credential_version >= 1),
    CONSTRAINT exchange_credentials_nonce_len CHECK (octet_length(nonce) = 12),
    CONSTRAINT exchange_credentials_master_key_id_len
        CHECK (char_length(master_key_id) BETWEEN 1 AND 128),
    CONSTRAINT exchange_credentials_master_key_version_min CHECK (master_key_version >= 1),
    CONSTRAINT exchange_credentials_fingerprint_len CHECK (char_length(fingerprint) = 8),
    CONSTRAINT exchange_credentials_status_allowed
        CHECK (status IN ('PENDING', 'ACTIVE', 'ROTATING', 'REVOKED', 'INVALID')),
    CONSTRAINT exchange_credentials_wrapped_destroyed
        CHECK (
            (wrapped_dek IS NULL) = (status IN ('REVOKED', 'INVALID'))
        ),
    CONSTRAINT exchange_credentials_revoked_ms_iff
        CHECK ((revoked_ms IS NOT NULL) = (status = 'REVOKED')),
    CONSTRAINT exchange_credentials_created_ms_nonneg CHECK (created_ms >= 0),
    CONSTRAINT exchange_credentials_updated_ms_nonneg CHECK (updated_ms >= 0),
    CONSTRAINT exchange_credentials_account_version_key
        UNIQUE (account_id, credential_version)
);

CREATE UNIQUE INDEX exchange_credentials_one_active_uidx
    ON exchange_credentials (account_id)
    WHERE status = 'ACTIVE';

CREATE UNIQUE INDEX exchange_credentials_one_pending_uidx
    ON exchange_credentials (account_id)
    WHERE status = 'PENDING';

CREATE TABLE credential_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    txid bigint NOT NULL DEFAULT txid_current(),
    occurred_ms bigint NOT NULL,
    actor_kind text NOT NULL,
    actor_id text NULL,
    action text NOT NULL,
    user_id text NOT NULL,
    account_id uuid NOT NULL,
    credential_id uuid NULL,
    detail_code text NULL,
    CONSTRAINT credential_audit_actor_kind_allowed
        CHECK (actor_kind IN ('USER', 'WORKER', 'OPERATOR', 'SYSTEM')),
    CONSTRAINT credential_audit_actor_id_len
        CHECK (actor_id IS NULL OR char_length(actor_id) BETWEEN 1 AND 128),
    CONSTRAINT credential_audit_action_allowed
        CHECK (action IN (
            'CREATE_ACCOUNT',
            'CREATE',
            'ACTIVATE',
            'INVALIDATE',
            'SESSION_OPEN',
            'REVOKE',
            'EXPIRE_PENDING',
            'REAPPLY_REVOKE'
        )),
    CONSTRAINT credential_audit_user_id_len
        CHECK (char_length(user_id) BETWEEN 1 AND 128),
    CONSTRAINT credential_audit_detail_code_shape
        CHECK (detail_code IS NULL OR detail_code ~ '^[A-Z0-9_]{1,64}$'),
    CONSTRAINT credential_audit_occurred_ms_nonneg CHECK (occurred_ms >= 0)
);

COMMENT ON TABLE exchange_accounts IS
    'Exchange account metadata. Only the server-side backend connection may touch this table.';
COMMENT ON TABLE exchange_credentials IS
    'Encrypted exchange credentials. Only the server-side backend connection may touch this table.';
COMMENT ON TABLE credential_audit IS
    'Append-only credential audit log. Only the server-side backend connection may touch this table.';
COMMENT ON COLUMN credential_audit.txid IS
    'Transaction id of the writer. The deferred audit trigger requires a matching row with txid = txid_current(), so a state change cannot commit unless its audit row was written in the same transaction.';

CREATE FUNCTION credentials_reject_account_delete()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'exchange_accounts rows cannot be deleted or truncated: % is not allowed', TG_OP;
END;
$$;

CREATE FUNCTION exchange_accounts_before_update()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.account_id IS DISTINCT FROM OLD.account_id
        OR NEW.user_id IS DISTINCT FROM OLD.user_id
        OR NEW.account_ref IS DISTINCT FROM OLD.account_ref
        OR NEW.exchange_code IS DISTINCT FROM OLD.exchange_code
        OR NEW.external_account_ref IS DISTINCT FROM OLD.external_account_ref
        OR NEW.environment IS DISTINCT FROM OLD.environment
    THEN
        RAISE EXCEPTION 'exchange_accounts immutable columns cannot change';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER exchange_accounts_before_update
    BEFORE UPDATE ON exchange_accounts
    FOR EACH ROW
    EXECUTE FUNCTION exchange_accounts_before_update();

CREATE TRIGGER exchange_accounts_no_delete
    BEFORE DELETE ON exchange_accounts
    FOR EACH ROW
    EXECUTE FUNCTION credentials_reject_account_delete();

CREATE TRIGGER exchange_accounts_no_truncate
    BEFORE TRUNCATE ON exchange_accounts
    FOR EACH STATEMENT
    EXECUTE FUNCTION credentials_reject_account_delete();

CREATE FUNCTION credentials_reject_credential_delete()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'exchange_credentials rows cannot be deleted or truncated: % is not allowed', TG_OP;
END;
$$;

CREATE FUNCTION exchange_credentials_before_insert()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.status <> 'PENDING' OR NEW.wrapped_dek IS NULL THEN
        RAISE EXCEPTION 'exchange_credentials insert must be a PENDING row with a wrapped key';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER exchange_credentials_before_insert
    BEFORE INSERT ON exchange_credentials
    FOR EACH ROW
    EXECUTE FUNCTION exchange_credentials_before_insert();

CREATE FUNCTION exchange_credentials_before_update()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id
        OR NEW.user_id IS DISTINCT FROM OLD.user_id
        OR NEW.account_id IS DISTINCT FROM OLD.account_id
        OR NEW.exchange_code IS DISTINCT FROM OLD.exchange_code
        OR NEW.environment IS DISTINCT FROM OLD.environment
        OR NEW.schema_name IS DISTINCT FROM OLD.schema_name
        OR NEW.schema_version IS DISTINCT FROM OLD.schema_version
        OR NEW.credential_version IS DISTINCT FROM OLD.credential_version
        OR NEW.ciphertext IS DISTINCT FROM OLD.ciphertext
        OR NEW.nonce IS DISTINCT FROM OLD.nonce
        OR NEW.master_key_id IS DISTINCT FROM OLD.master_key_id
        OR NEW.master_key_version IS DISTINCT FROM OLD.master_key_version
        OR NEW.fingerprint IS DISTINCT FROM OLD.fingerprint
        OR NEW.created_ms IS DISTINCT FROM OLD.created_ms
    THEN
        RAISE EXCEPTION 'exchange_credentials immutable columns cannot change';
    END IF;
    IF OLD.wrapped_dek IS NULL AND NEW.wrapped_dek IS NOT NULL THEN
        RAISE EXCEPTION 'exchange_credentials wrapped key cannot be restored';
    END IF;
    IF OLD.wrapped_dek IS NOT NULL
        AND NEW.wrapped_dek IS NOT NULL
        AND NEW.wrapped_dek IS DISTINCT FROM OLD.wrapped_dek
    THEN
        RAISE EXCEPTION 'exchange_credentials wrapped key cannot be replaced';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status THEN
        IF NOT (
            (OLD.status = 'PENDING' AND NEW.status IN ('ACTIVE', 'INVALID', 'REVOKED'))
            OR (OLD.status = 'ACTIVE' AND NEW.status IN ('INVALID', 'REVOKED'))
            -- A later rotation task adds ACTIVE -> ROTATING and ROTATING -> REVOKED
            -- together with their audit actions.
            OR (OLD.status = 'INVALID' AND NEW.status = 'REVOKED')
        ) THEN
            RAISE EXCEPTION 'exchange_credentials status transition is not allowed';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER exchange_credentials_before_update
    BEFORE UPDATE ON exchange_credentials
    FOR EACH ROW
    EXECUTE FUNCTION exchange_credentials_before_update();

CREATE TRIGGER exchange_credentials_no_delete
    BEFORE DELETE ON exchange_credentials
    FOR EACH ROW
    EXECUTE FUNCTION credentials_reject_credential_delete();

CREATE TRIGGER exchange_credentials_no_truncate
    BEFORE TRUNCATE ON exchange_credentials
    FOR EACH STATEMENT
    EXECUTE FUNCTION credentials_reject_credential_delete();

CREATE FUNCTION credentials_reject_audit_mutation()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'credential_audit is append-only: % is not allowed', TG_OP;
END;
$$;

CREATE TRIGGER credential_audit_no_update
    BEFORE UPDATE ON credential_audit
    FOR EACH ROW
    EXECUTE FUNCTION credentials_reject_audit_mutation();

CREATE TRIGGER credential_audit_no_delete
    BEFORE DELETE ON credential_audit
    FOR EACH ROW
    EXECUTE FUNCTION credentials_reject_audit_mutation();

CREATE TRIGGER credential_audit_no_truncate
    BEFORE TRUNCATE ON credential_audit
    FOR EACH STATEMENT
    EXECUTE FUNCTION credentials_reject_audit_mutation();

-- The audit row must share this transaction id. A later transaction cannot
-- attach an old audit row to a new change, and a change cannot commit alone.
CREATE FUNCTION exchange_accounts_require_audit()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM credential_audit
         WHERE account_id = NEW.account_id
           AND user_id = NEW.user_id
           AND txid = txid_current()
           AND action = 'CREATE_ACCOUNT'
    ) THEN
        RAISE EXCEPTION 'exchange_accounts insert requires a same-transaction audit row';
    END IF;
    RETURN NEW;
END;
$$;

CREATE CONSTRAINT TRIGGER exchange_accounts_audit
    AFTER INSERT ON exchange_accounts
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    EXECUTE FUNCTION exchange_accounts_require_audit();

CREATE FUNCTION exchange_credentials_require_audit()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    expected text[];
BEGIN
    IF TG_OP = 'INSERT' THEN
        expected := ARRAY['CREATE'];
    ELSIF NEW.status = 'ACTIVE' AND OLD.status IS DISTINCT FROM NEW.status THEN
        expected := ARRAY['ACTIVATE'];
    ELSIF NEW.status = 'INVALID' AND OLD.status IS DISTINCT FROM NEW.status THEN
        expected := ARRAY['INVALIDATE', 'EXPIRE_PENDING'];
    ELSIF NEW.status = 'REVOKED' AND OLD.status IS DISTINCT FROM NEW.status THEN
        expected := ARRAY['REVOKE', 'REAPPLY_REVOKE'];
    ELSIF NEW.wrapped_dek IS DISTINCT FROM OLD.wrapped_dek THEN
        expected := ARRAY['REVOKE', 'REAPPLY_REVOKE', 'INVALIDATE', 'EXPIRE_PENDING'];
    ELSE
        RETURN NEW;
    END IF;
    IF NOT EXISTS (
        SELECT 1
          FROM credential_audit
         WHERE credential_id = NEW.id
           AND user_id = NEW.user_id
           AND account_id = NEW.account_id
           AND txid = txid_current()
           AND action = ANY (expected)
    ) THEN
        RAISE EXCEPTION 'exchange_credentials change requires a same-transaction audit row';
    END IF;
    RETURN NEW;
END;
$$;

CREATE CONSTRAINT TRIGGER exchange_credentials_audit_insert
    AFTER INSERT ON exchange_credentials
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    EXECUTE FUNCTION exchange_credentials_require_audit();

CREATE CONSTRAINT TRIGGER exchange_credentials_audit_update
    AFTER UPDATE ON exchange_credentials
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    WHEN (
        OLD.status IS DISTINCT FROM NEW.status
        OR OLD.wrapped_dek IS DISTINCT FROM NEW.wrapped_dek
    )
    EXECUTE FUNCTION exchange_credentials_require_audit();

ALTER TABLE exchange_accounts ENABLE ROW LEVEL SECURITY;
ALTER TABLE exchange_credentials ENABLE ROW LEVEL SECURITY;
ALTER TABLE credential_audit ENABLE ROW LEVEL SECURITY;

-- Default deny: RLS is on and no policies are created.
-- anon and authenticated exist on Supabase and are absent on plain Postgres.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON TABLE exchange_accounts, exchange_credentials, credential_audit FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON TABLE exchange_accounts, exchange_credentials, credential_audit FROM authenticated;
    END IF;
END;
$$;
