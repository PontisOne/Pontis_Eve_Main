CREATE TABLE IF NOT EXISTS candidate_resume_processing_jobs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    candidate_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    resume_fingerprint TEXT NOT NULL,
    source_filename TEXT NOT NULL,
    source_path TEXT NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'queued',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    lease_until TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ,
    CONSTRAINT candidate_resume_processing_jobs_status_check
        CHECK (status IN ('queued', 'processing', 'completed', 'failed')),
    CONSTRAINT candidate_resume_processing_jobs_fingerprint_unique
        UNIQUE (candidate_id, resume_fingerprint)
);

CREATE INDEX IF NOT EXISTS idx_crpj_claimable
    ON candidate_resume_processing_jobs (status, lease_until, created_at);

CREATE INDEX IF NOT EXISTS idx_crpj_candidate
    ON candidate_resume_processing_jobs (candidate_id, created_at DESC);
