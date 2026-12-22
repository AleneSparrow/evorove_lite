-- Stage 5.10 (Conversations tab): when the owner last opened a person's
-- dialogue, so the list can sort by that instead of raw message activity.
ALTER TABLE people ADD COLUMN messages_opened_at TEXT;
