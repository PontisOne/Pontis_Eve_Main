-- Durable request identity for candidate chat retries.
-- A processing row is never auto-replayed after an ambiguous provider timeout.
BEGIN;

CREATE TABLE IF NOT EXISTS candidate_chat_requests (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    candidate_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    user_message_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('processing', 'completed', 'failed')),
    response_payload JSONB,
    profile_updates_payload JSONB,
    processing_stage TEXT NOT NULL DEFAULT 'claimed'
        CHECK (processing_stage IN ('claimed', 'profile_committed', 'side_effects_pending', 'side_effects_completed', 'completed', 'failed')),
    error_message TEXT,
    processing_started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (candidate_id, session_id, request_id)
);

CREATE INDEX IF NOT EXISTS idx_ccr_processing
ON candidate_chat_requests(status, processing_started_at);

COMMIT;
