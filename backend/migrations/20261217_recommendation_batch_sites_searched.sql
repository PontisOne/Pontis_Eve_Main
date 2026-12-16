-- How many company career sites the jobs considered for a batch came from.
-- Eve quotes it when she tells the candidate their matches are ready.
ALTER TABLE candidate_recommendation_batches
    ADD COLUMN IF NOT EXISTS sites_searched INTEGER NULL;
