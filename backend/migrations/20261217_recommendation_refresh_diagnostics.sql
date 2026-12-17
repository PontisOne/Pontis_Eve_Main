-- Store aggregate recommendation-refresh diagnostics without candidate profile data.
CREATE TABLE IF NOT EXISTS candidate_recommendation_refresh_diagnostics (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    candidate_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    snapshot_revision BIGINT NULL,
    refresh_correlation_id TEXT NOT NULL,
    refreshed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    execution_status TEXT NOT NULL,
    final_recommendation_count INTEGER NOT NULL DEFAULT 0,
    stage_counts JSONB NOT NULL DEFAULT '{}'::jsonb,
    rejection_reasons JSONB NOT NULL DEFAULT '{}'::jsonb,
    failure_stage TEXT NULL,
    CONSTRAINT candidate_recommendation_refresh_diagnostics_status_check
        CHECK (execution_status IN (
            'running', 'completed', 'completed_empty', 'failed', 'interrupted'
        ))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_candidate_recommendation_refresh_diagnostics_refresh
    ON candidate_recommendation_refresh_diagnostics (refresh_correlation_id);

CREATE INDEX IF NOT EXISTS idx_candidate_recommendation_refresh_diagnostics_candidate
    ON candidate_recommendation_refresh_diagnostics (candidate_id, refreshed_at DESC);
