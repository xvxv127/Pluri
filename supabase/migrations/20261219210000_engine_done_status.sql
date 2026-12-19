-- Engine DONE status. Runs on plain Postgres 15+ and on Supabase.
-- Adds DONE to the existing status checks. Does not edit earlier migrations.
-- Safe to apply twice: each check is dropped if present, then added again.

ALTER TABLE engine_legs DROP CONSTRAINT IF EXISTS engine_legs_status_allowed;
ALTER TABLE engine_legs
    ADD CONSTRAINT engine_legs_status_allowed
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
        'NEEDS_REVIEW',
        'DONE'
    ));

ALTER TABLE engine_events DROP CONSTRAINT IF EXISTS engine_events_status_allowed;
ALTER TABLE engine_events
    ADD CONSTRAINT engine_events_status_allowed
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
        'NEEDS_REVIEW',
        'DONE'
    ));
