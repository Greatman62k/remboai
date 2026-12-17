-- Roll back 051_glance_pairing_confirmations.sql.
DROP INDEX IF EXISTS glance_pairing_confirmation_active_owner_idx;
DROP INDEX IF EXISTS glance_pairing_confirmation_expiry_idx;
DROP TABLE IF EXISTS glance_pairing_confirmations;
