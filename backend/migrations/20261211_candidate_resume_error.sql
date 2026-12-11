-- Persist candidate-safe resume processing errors for onboarding status polling.
ALTER TABLE candidates
    ADD COLUMN IF NOT EXISTS last_error TEXT;
