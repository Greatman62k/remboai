-- Walk-in policy is an owner-confirmed business fact. Existing salons default
-- to unknown so the assistant never assumes walk-ins are accepted.
ALTER TABLE salons
    ADD COLUMN IF NOT EXISTS walk_in_policy text NOT NULL DEFAULT 'unknown';

ALTER TABLE salons
    ADD COLUMN IF NOT EXISTS walk_in_policy_updated_at timestamptz;

ALTER TABLE salons
    ADD COLUMN IF NOT EXISTS walk_in_policy_updated_by text;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'salons_walk_in_policy_check') THEN
        ALTER TABLE salons ADD CONSTRAINT salons_walk_in_policy_check
            CHECK (walk_in_policy IN ('unknown', 'welcome', 'appointments_only', 'owner_confirmation'));
    END IF;
END $$;
