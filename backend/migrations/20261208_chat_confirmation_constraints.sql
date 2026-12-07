-- Prevent concurrent duplicate pending proposals without blocking a later
-- legitimate proposal after the prior one is resolved.
BEGIN;

CREATE UNIQUE INDEX IF NOT EXISTS uq_cpc_pending_operation
ON candidate_profile_confirmations(candidate_id, session_id, field, proposed_value)
WHERE status = 'pending';

COMMIT;
