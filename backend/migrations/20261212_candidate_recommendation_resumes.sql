-- Recommendation-scoped Resume Editor state.
-- This migration intentionally does not backfill legacy candidate-level
-- edited-resume metadata or alter any existing candidate/application rows.
CREATE TABLE IF NOT EXISTS candidate_recommendation_resumes (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    candidate_id UUID NOT NULL
        REFERENCES candidates(id) ON DELETE CASCADE,
    recommendation_id UUID NOT NULL
        REFERENCES candidate_job_recommendations(id) ON DELETE CASCADE,
    job_id UUID NULL
        REFERENCES job_descriptions(id) ON DELETE SET NULL,

    original_resume_storage_key TEXT NULL,
    original_resume_fingerprint TEXT NULL,
    original_resume_mime_type TEXT NULL,

    edited_resume_storage_key TEXT NULL,
    edited_resume_filename TEXT NULL,
    edited_resume_mime_type TEXT NULL,
    edited_resume_fingerprint TEXT NULL,
    document_edit_version INTEGER NOT NULL DEFAULT 0
        CHECK (document_edit_version >= 0),

    parsed_resume_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    applied_document_change_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    confirmation_state JSONB NOT NULL DEFAULT '{}'::jsonb,

    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),

    CONSTRAINT uq_candidate_recommendation_resumes_scope
        UNIQUE (candidate_id, recommendation_id)
);

CREATE INDEX IF NOT EXISTS idx_crr_candidate_updated
    ON candidate_recommendation_resumes (candidate_id, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_crr_recommendation
    ON candidate_recommendation_resumes (recommendation_id);

