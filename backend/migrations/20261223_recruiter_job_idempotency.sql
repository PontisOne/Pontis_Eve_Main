CREATE TABLE IF NOT EXISTS recruiter_job_idempotency (
    idempotency_key TEXT PRIMARY KEY,
    job_id UUID NOT NULL REFERENCES job_descriptions(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
