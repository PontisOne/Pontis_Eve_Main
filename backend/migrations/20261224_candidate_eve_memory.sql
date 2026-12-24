-- Eve's private memory of a candidate: every question she needs answered,
-- with its status and answer, and every detail they told her on the call or
-- in the chat. One row per candidate, so it survives a refresh, a new
-- device, a new resume and a new call. Never shown on the profile.
CREATE TABLE IF NOT EXISTS candidate_eve_memory (
    candidate_id UUID PRIMARY KEY REFERENCES candidates(id) ON DELETE CASCADE,
    memory JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
