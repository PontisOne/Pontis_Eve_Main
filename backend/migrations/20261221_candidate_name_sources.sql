ALTER TABLE candidates
    ADD COLUMN IF NOT EXISTS auth_name text,
    ADD COLUMN IF NOT EXISTS resume_name text,
    ADD COLUMN IF NOT EXISTS display_name text,
    ADD COLUMN IF NOT EXISTS display_name_source text;

UPDATE candidates
SET display_name = NULLIF(BTRIM(name), ''),
    display_name_source = COALESCE(display_name_source, 'legacy')
WHERE display_name IS NULL;

UPDATE candidates
SET auth_name = COALESCE(auth_name, NULLIF(BTRIM(name), ''))
WHERE auth_name IS NULL
  AND (created_by_source IN ('google_oidc', 'linkedin_oidc')
       OR source IN ('google_oidc', 'linkedin_oidc', 'google', 'linkedin'));
