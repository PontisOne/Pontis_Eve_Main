ALTER TABLE candidate_preferences
    ADD COLUMN IF NOT EXISTS job_search_status VARCHAR(32);

ALTER TABLE candidate_preferences
    DROP CONSTRAINT IF EXISTS candidate_preferences_job_search_status_check;

ALTER TABLE candidate_preferences
    ADD CONSTRAINT candidate_preferences_job_search_status_check
    CHECK (job_search_status IS NULL OR job_search_status IN ('happy_where_i_am', 'actively_looking'));
