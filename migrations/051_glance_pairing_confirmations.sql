-- Short-lived owner-chat confirmations for conversational Glance pairing.
-- A pending request may wait for the owner to name one salon when a shared
-- Telegram bot serves several of the owner's businesses.
CREATE TABLE glance_pairing_confirmations (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_identity text NOT NULL,
    bot_id text NOT NULL,
    salon_id uuid REFERENCES salons(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz,
    cancelled_at timestamptz,
    CHECK (expires_at > created_at),
    CHECK (consumed_at IS NULL OR cancelled_at IS NULL)
);

CREATE UNIQUE INDEX glance_pairing_confirmation_active_owner_idx
    ON glance_pairing_confirmations (owner_identity, bot_id)
    WHERE consumed_at IS NULL AND cancelled_at IS NULL;

CREATE INDEX glance_pairing_confirmation_expiry_idx
    ON glance_pairing_confirmations (expires_at)
    WHERE consumed_at IS NULL AND cancelled_at IS NULL;
