-- Rate-limits read-triggered recommendation refreshes (GET /jobs) so a free
-- candidate who has opened every match gets at most one forced re-match per
-- job-ingestion window instead of one per poll.
ALTER TABLE candidate_recommendation_refresh_retries
    ADD COLUMN IF NOT EXISTS last_forced_at TIMESTAMPTZ NULL;
