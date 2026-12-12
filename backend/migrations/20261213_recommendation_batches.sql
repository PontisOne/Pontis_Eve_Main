-- Identify each successfully persisted full recommendation refresh.
CREATE TABLE IF NOT EXISTS candidate_recommendation_batches (
    id UUID PRIMARY KEY,
    candidate_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    snapshot_revision BIGINT NOT NULL,
    snapshot_hash CHAR(64) NOT NULL,
    refresh_correlation_id TEXT NULL,
    status TEXT NOT NULL DEFAULT 'committed',
    generated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT candidate_recommendation_batches_status_check
        CHECK (status IN ('committed'))
);

CREATE INDEX IF NOT EXISTS idx_candidate_recommendation_batches_candidate
    ON candidate_recommendation_batches (candidate_id, generated_at DESC);

ALTER TABLE candidate_job_recommendations
    ADD COLUMN IF NOT EXISTS batch_id UUID NULL
        REFERENCES candidate_recommendation_batches(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_candidate_job_recommendations_batch
    ON candidate_job_recommendations (batch_id);
