-- Set the default for newly created preference rows without changing existing values.
ALTER TABLE candidate_preferences
    ALTER COLUMN open_to_opportunities SET DEFAULT TRUE;

-- Rollback:
-- ALTER TABLE candidate_preferences
--     ALTER COLUMN open_to_opportunities SET DEFAULT FALSE;
