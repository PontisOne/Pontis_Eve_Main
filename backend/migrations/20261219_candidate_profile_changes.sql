-- Every change to a candidate's profile, from the dashboard, the chat or a
-- replaced resume: what it was, what it became and where the change came
-- from. Eve asks why only for the big ones (asked_at), once each.
CREATE TABLE IF NOT EXISTS candidate_profile_changes (
    id BIGSERIAL PRIMARY KEY,
    candidate_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    field TEXT NOT NULL,
    label TEXT NOT NULL,
    before_value JSONB NULL,
    after_value JSONB NULL,
    -- A short description such as "removed the Infosys role" when the change
    -- is big enough for Eve to ask about; NULL for small changes.
    big_change TEXT NULL,
    asked_at TIMESTAMPTZ NULL,
    reason TEXT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_candidate_profile_changes_candidate
    ON candidate_profile_changes (candidate_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_candidate_profile_changes_unasked
    ON candidate_profile_changes (candidate_id, created_at)
    WHERE big_change IS NOT NULL AND asked_at IS NULL;
