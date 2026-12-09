-- Prompt-first Eve flow: voice call identity and reprocessable webhook events.
-- Additive and idempotent; safe to run more than once.
BEGIN;

ALTER TABLE candidate_voice_intakes
    ADD COLUMN IF NOT EXISTS vapi_call_id TEXT;

CREATE INDEX IF NOT EXISTS idx_cvi_candidate_call
ON candidate_voice_intakes(candidate_id, vapi_call_id)
WHERE vapi_call_id IS NOT NULL;

ALTER TABLE candidate_voice_provider_events
    ADD COLUMN IF NOT EXISTS attempt_count INTEGER NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS last_error TEXT,
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now();

-- One row per candidate: the analyst/profile-writer run sequence. A run only
-- persists when its sequence is newer than the last completed one, so the
-- newest input always wins. Manual profile edits wait in pending_edits until
-- the writer has applied them.
CREATE TABLE IF NOT EXISTS candidate_eve_ai_state (
    candidate_id UUID PRIMARY KEY REFERENCES candidates(id) ON DELETE CASCADE,
    requested_seq BIGINT NOT NULL DEFAULT 0,
    completed_seq BIGINT NOT NULL DEFAULT 0,
    failed_seq BIGINT NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'idle',
    last_source TEXT,
    last_error TEXT,
    writer_seen_candidate_messages INTEGER NOT NULL DEFAULT 0,
    pending_edits JSONB NOT NULL DEFAULT '[]'::jsonb,
    requested_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_ceas_pending
ON candidate_eve_ai_state(updated_at)
WHERE requested_seq > completed_seq;

COMMIT;
