-- When the candidate asks Eve for better jobs, the matches they had already
-- seen are replaced: hidden from New jobs with hidden_reason 'replaced', kept
-- under Earlier matches, and not recommended again for 30 days.
ALTER TABLE candidate_job_recommendations
    ADD COLUMN IF NOT EXISTS replaced_at TIMESTAMPTZ NULL;

CREATE INDEX IF NOT EXISTS idx_candidate_job_recommendations_replaced
    ON candidate_job_recommendations (candidate_id, replaced_at)
    WHERE replaced_at IS NOT NULL;
