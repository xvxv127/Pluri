-- Engine leg order specs. Runs on plain Postgres 15+ and on Supabase.
-- No extensions. No ON DELETE CASCADE.
-- Applied after 20261219154000_engine_schema.sql. Does not alter that migration.
-- Only the server-side backend connection may touch this table.

CREATE TABLE engine_leg_orders (
    leg_id uuid PRIMARY KEY
        REFERENCES engine_legs (leg_id)
        ON DELETE RESTRICT,
    spec jsonb NOT NULL,
    created_ms bigint NOT NULL,
    CONSTRAINT engine_leg_orders_created_ms_nonneg
        CHECK (created_ms >= 0),
    CONSTRAINT engine_leg_orders_spec_object
        CHECK (jsonb_typeof(spec) = 'object'),
    CONSTRAINT engine_leg_orders_spec_no_client_order_id
        CHECK (NOT COALESCE(spec ? 'client_order_id', false))
);

COMMENT ON TABLE engine_leg_orders IS
    'Immutable order spec per engine leg. Only the server-side backend connection may touch this table.';

CREATE FUNCTION engine_reject_leg_orders_mutation()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'engine_leg_orders is immutable: % is not allowed', TG_OP;
END;
$$;

CREATE TRIGGER engine_leg_orders_no_update
    BEFORE UPDATE ON engine_leg_orders
    FOR EACH ROW
    EXECUTE FUNCTION engine_reject_leg_orders_mutation();

CREATE TRIGGER engine_leg_orders_no_delete
    BEFORE DELETE ON engine_leg_orders
    FOR EACH ROW
    EXECUTE FUNCTION engine_reject_leg_orders_mutation();

CREATE TRIGGER engine_leg_orders_no_truncate
    BEFORE TRUNCATE ON engine_leg_orders
    FOR EACH STATEMENT
    EXECUTE FUNCTION engine_reject_leg_orders_mutation();

CREATE FUNCTION engine_legs_require_order_spec()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM engine_leg_orders
        WHERE leg_id = NEW.leg_id
    ) THEN
        RAISE EXCEPTION
            'engine_legs row must have an engine_leg_orders spec';
    END IF;
    RETURN NEW;
END;
$$;

CREATE CONSTRAINT TRIGGER engine_legs_require_spec
    AFTER INSERT ON engine_legs
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    EXECUTE FUNCTION engine_legs_require_order_spec();

ALTER TABLE engine_leg_orders ENABLE ROW LEVEL SECURITY;

-- Default deny: RLS is on and no policies are created.
-- anon and authenticated exist on Supabase and are absent on plain Postgres.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON TABLE engine_leg_orders FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON TABLE engine_leg_orders FROM authenticated;
    END IF;
END;
$$;
