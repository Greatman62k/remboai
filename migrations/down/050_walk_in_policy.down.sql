-- Roll back 050_walk_in_policy.sql.
ALTER TABLE salons DROP CONSTRAINT IF EXISTS salons_walk_in_policy_check;
ALTER TABLE salons
    DROP COLUMN IF EXISTS walk_in_policy_updated_by,
    DROP COLUMN IF EXISTS walk_in_policy_updated_at,
    DROP COLUMN IF EXISTS walk_in_policy;
