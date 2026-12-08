-- Add ownership fencing and leases for crash-safe candidate chat retries.
BEGIN;

ALTER TABLE candidate_chat_requests
    ADD COLUMN IF NOT EXISTS owner_token UUID,
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS matching_completed_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_ccr_lease_expiry
ON candidate_chat_requests(status, lease_expires_at);

COMMIT;
