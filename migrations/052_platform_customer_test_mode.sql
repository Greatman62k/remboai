-- Explicit platform-admin test customers. The synthetic sender remains distinct
-- from the admin's owner identity, while approved test replies are bound to the
-- same admin Telegram chat that started the test.
CREATE TABLE platform_customer_test_sessions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    controller_sender text NOT NULL CHECK (controller_sender LIKE 'tg:%'),
    salon_id uuid NOT NULL REFERENCES salons(id) ON DELETE CASCADE,
    phone_number_id text NOT NULL,
    customer_wa_id text NOT NULL UNIQUE CHECK (customer_wa_id LIKE 'tg:test:%'),
    customer_label text NOT NULL CHECK (char_length(customer_label) BETWEEN 1 AND 40),
    scenario text NOT NULL CHECK (char_length(scenario) BETWEEN 1 AND 40),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    stopped_at timestamptz,
    CHECK (expires_at > created_at)
);

CREATE UNIQUE INDEX platform_customer_test_one_open_per_admin
    ON platform_customer_test_sessions (controller_sender)
    WHERE stopped_at IS NULL;

CREATE INDEX platform_customer_test_salon_sender
    ON platform_customer_test_sessions (salon_id, customer_wa_id);
