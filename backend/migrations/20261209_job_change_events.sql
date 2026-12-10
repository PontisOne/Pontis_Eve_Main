CREATE TABLE IF NOT EXISTS job_change_events (
    event_id UUID PRIMARY KEY,
    job_id UUID NOT NULL REFERENCES job_descriptions(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL CHECK (event_type IN (
        'job_created', 'job_updated', 'job_activated', 'job_deactivated'
    )),
    job_revision TEXT NOT NULL,
    changed_fields JSONB NOT NULL DEFAULT '[]'::jsonb,
    status TEXT NOT NULL DEFAULT 'pending_indexing' CHECK (
        status IN ('pending_indexing', 'ready', 'processing', 'succeeded', 'failed', 'dead_letter')
    ),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_error TEXT NULL,
    claimed_at TIMESTAMPTZ NULL,
    claim_token UUID NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ NULL,
    UNIQUE (job_id, job_revision, event_type)
);

CREATE INDEX IF NOT EXISTS idx_job_change_events_due
    ON job_change_events (status, next_retry_at);

CREATE INDEX IF NOT EXISTS idx_job_change_events_job
    ON job_change_events (job_id, created_at);
