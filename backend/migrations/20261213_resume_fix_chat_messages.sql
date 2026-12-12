-- Fix My Resume chat history, one session per (candidate, recommendation).
-- Kept separate from Eve's main chat tables so the two conversations can
-- never mix. ``seq`` orders turns: a user message and Eve's reply are stored
-- in one transaction and share the same now() timestamp.
CREATE TABLE IF NOT EXISTS resume_fix_chat_messages (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    seq BIGINT GENERATED ALWAYS AS IDENTITY,
    candidate_id UUID NOT NULL
        REFERENCES candidates(id) ON DELETE CASCADE,
    recommendation_id UUID NOT NULL
        REFERENCES candidate_job_recommendations(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_resume_fix_chat_session
    ON resume_fix_chat_messages (candidate_id, recommendation_id, seq);
