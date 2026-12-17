-- Roll back 049_glance_transcription_quota.sql.
-- Rows in the transcription_session scope cannot survive the narrower
-- constraint, so they are removed first (rate counters only; no business data).
DELETE FROM glance_rate_limits WHERE scope = 'transcription_session';

ALTER TABLE glance_rate_limits DROP CONSTRAINT glance_rate_limits_scope_check;
ALTER TABLE glance_rate_limits ADD CONSTRAINT glance_rate_limits_scope_check
    CHECK (scope IN (
        'exchange_source', 'exchange_owner', 'pair_generation_owner',
        'read_session', 'write_session'
    ));
