CREATE TABLE IF NOT EXISTS candidate_application_feedback (
    candidate_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    recommendation_id UUID NOT NULL REFERENCES candidate_job_recommendations(id) ON DELETE CASCADE,
    reason_code TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (candidate_id, recommendation_id)
);

CREATE INDEX IF NOT EXISTS candidate_application_feedback_recent
    ON candidate_application_feedback (candidate_id, updated_at DESC);
