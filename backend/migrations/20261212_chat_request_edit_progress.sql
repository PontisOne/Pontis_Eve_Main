-- Live progress of an explicit profile edit made from chat, shown to the
-- candidate while the chat turn runs: {"stage": ..., "label": ...}.
BEGIN;

ALTER TABLE candidate_chat_requests
    ADD COLUMN IF NOT EXISTS edit_progress JSONB;

COMMIT;
