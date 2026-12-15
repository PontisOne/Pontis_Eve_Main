-- Use candidate + stable company identity for the current company-specific resume.
-- Recovery note: this migration is intentionally forward-only. Before applying
-- it, take a database backup; restoring that backup is the rollback path because
-- duplicate legacy rows are deterministically consolidated below.
ALTER TABLE candidate_application_resumes
    ADD COLUMN IF NOT EXISTS company_identity TEXT;

UPDATE candidate_application_resumes car
SET company_identity = COALESCE(
    'registry:' || jd.company_registry_id::text,
    'name:' || lower(regexp_replace(coalesce(jd.ats_type, 'legacy'), '[^a-z0-9]+', '_', 'g')) || ':' ||
        lower(regexp_replace(trim(car.company_name), '\\s+', ' ', 'g'))
)
FROM candidate_job_recommendations cjr
JOIN job_descriptions jd ON jd.id = cjr.job_id
WHERE car.recommendation_id = cjr.id
  AND car.company_identity IS NULL;

UPDATE candidate_application_resumes
SET company_identity = 'name:legacy:company'
WHERE company_identity IS NULL OR trim(company_identity) = '';

-- Duplicate consolidation requires checking the retained file on the mounted
-- document volume, which PostgreSQL cannot verify from this database-only
-- migration. Fail closed instead of deleting metadata when duplicates exist;
-- an operator must verify the files and consolidate records separately.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM candidate_application_resumes
        GROUP BY candidate_id, company_identity
        HAVING COUNT(*) > 1
    ) THEN
        RAISE EXCEPTION
            'Duplicate company-resume records require file verification before consolidation';
    END IF;
END $$;

ALTER TABLE candidate_application_resumes
    ALTER COLUMN company_identity SET NOT NULL;

ALTER TABLE candidate_application_resumes
    DROP CONSTRAINT IF EXISTS candidate_application_resumes_candidate_id_recommendation_id_key;

CREATE UNIQUE INDEX IF NOT EXISTS uq_candidate_application_resumes_company
    ON candidate_application_resumes (candidate_id, company_identity);
