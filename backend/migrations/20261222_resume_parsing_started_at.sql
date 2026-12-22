-- When resume processing last started. A resume still "pending" long after
-- this was left behind by a stopped server; the retry worker marks it failed
-- so the candidate sees Retry instead of a button that never enables.
-- Sign-up rows are "pending" too, but never have this set, so they are left
-- alone.
ALTER TABLE candidates
    ADD COLUMN IF NOT EXISTS parsing_started_at timestamptz;
