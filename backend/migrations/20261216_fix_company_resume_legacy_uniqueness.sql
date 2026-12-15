-- Corrective migration for environments where the original company-resume
-- migration already ran but PostgreSQL retained a generated/truncated index
-- name for the obsolete recommendation-based uniqueness rule.
--
-- This migration never deletes rows or files. Apply only after taking the
-- normal database backup required for schema changes. The catalog operations
-- below run in the transaction opened by psql; dropping a constraint/index may
-- briefly block writes to this table.

DO $$
DECLARE
    legacy_index record;
BEGIN
    FOR legacy_index IN
        SELECT
            table_ns.nspname AS table_schema,
            table_rel.relname AS table_name,
            index_ns.nspname AS index_schema,
            index_rel.relname AS index_name,
            constraint_row.conname AS constraint_name
        FROM pg_class AS table_rel
        JOIN pg_namespace AS table_ns ON table_ns.oid = table_rel.relnamespace
        JOIN pg_index AS index_row ON index_row.indrelid = table_rel.oid
        JOIN pg_class AS index_rel ON index_rel.oid = index_row.indexrelid
        JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
        LEFT JOIN pg_constraint AS constraint_row
            ON constraint_row.conindid = index_row.indexrelid
           AND constraint_row.contype = 'u'
        WHERE table_ns.nspname = current_schema()
          AND table_rel.relname = 'candidate_application_resumes'
          AND index_row.indisunique
          AND index_row.indpred IS NULL
          AND index_row.indexprs IS NULL
          AND index_row.indnkeyatts = 2
          AND ARRAY(
              SELECT attribute.attname
              FROM unnest(index_row.indkey) WITH ORDINALITY AS key(attnum, position)
              JOIN pg_attribute AS attribute
                ON attribute.attrelid = table_rel.oid
               AND attribute.attnum = key.attnum
              ORDER BY key.position
          ) = ARRAY['candidate_id', 'recommendation_id']::name[]
    LOOP
        IF legacy_index.constraint_name IS NOT NULL THEN
            EXECUTE format(
                'ALTER TABLE %I.%I DROP CONSTRAINT %I',
                legacy_index.table_schema,
                legacy_index.table_name,
                legacy_index.constraint_name
            );
        ELSE
            EXECUTE format(
                'DROP INDEX IF EXISTS %I.%I',
                legacy_index.index_schema,
                legacy_index.index_name
            );
        END IF;
    END LOOP;
END $$;

DO $$
DECLARE
    company_index_count integer;
    named_index_definition text;
    named_index_is_correct boolean;
BEGIN
    SELECT COUNT(*)
    INTO company_index_count
    FROM pg_class AS table_rel
    JOIN pg_namespace AS table_ns ON table_ns.oid = table_rel.relnamespace
    JOIN pg_index AS index_row ON index_row.indrelid = table_rel.oid
    JOIN pg_class AS index_rel ON index_rel.oid = index_row.indexrelid
    WHERE table_ns.nspname = current_schema()
      AND table_rel.relname = 'candidate_application_resumes'
      AND index_row.indisunique
      AND index_row.indpred IS NULL
      AND index_row.indexprs IS NULL
      AND index_row.indnkeyatts = 2
      AND ARRAY(
          SELECT attribute.attname
          FROM unnest(index_row.indkey) WITH ORDINALITY AS key(attnum, position)
          JOIN pg_attribute AS attribute
            ON attribute.attrelid = table_rel.oid
           AND attribute.attnum = key.attnum
          ORDER BY key.position
      ) = ARRAY['candidate_id', 'company_identity']::name[];

    SELECT pg_get_indexdef(index_rel.oid)
    INTO named_index_definition
    FROM pg_class AS index_rel
    JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
    WHERE index_ns.nspname = current_schema()
      AND index_rel.relname = 'uq_candidate_application_resumes_company';

    SELECT EXISTS (
        SELECT 1
        FROM pg_class AS table_rel
        JOIN pg_namespace AS table_ns ON table_ns.oid = table_rel.relnamespace
        JOIN pg_index AS index_row ON index_row.indrelid = table_rel.oid
        JOIN pg_class AS index_rel ON index_rel.oid = index_row.indexrelid
        JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
        WHERE table_ns.nspname = current_schema()
          AND table_rel.relname = 'candidate_application_resumes'
          AND index_ns.nspname = current_schema()
          AND index_rel.relname = 'uq_candidate_application_resumes_company'
          AND index_row.indisunique
          AND index_row.indpred IS NULL
          AND index_row.indexprs IS NULL
          AND index_row.indnkeyatts = 2
          AND ARRAY(
              SELECT attribute.attname
              FROM unnest(index_row.indkey) WITH ORDINALITY AS key(attnum, position)
              JOIN pg_attribute AS attribute
                ON attribute.attrelid = table_rel.oid
               AND attribute.attnum = key.attnum
              ORDER BY key.position
          ) = ARRAY['candidate_id', 'company_identity']::name[]
    )
    INTO named_index_is_correct;

    IF named_index_definition IS NOT NULL AND NOT named_index_is_correct THEN
        RAISE EXCEPTION
            'Named company-resume index exists with an unexpected definition: %',
            named_index_definition;
    ELSIF company_index_count = 0 THEN
        EXECUTE format(
            'CREATE UNIQUE INDEX %I ON %I.%I (candidate_id, company_identity)',
            'uq_candidate_application_resumes_company',
            current_schema(),
            'candidate_application_resumes'
        );
    END IF;
END $$;
