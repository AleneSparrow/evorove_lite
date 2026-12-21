-- Stage 5.9 (Messages tab): "seen" tracking for the unread badge, and a
-- Microsoft Graph webLink for an inbound Outlook message so the thread can
-- deep-link into the owner's real mailbox (Gmail already has
-- gmail_thread_id from migration 013).
ALTER TABLE messages ADD COLUMN seen_at TEXT;
ALTER TABLE messages ADD COLUMN web_link TEXT;

-- Messages already in the database were, by definition, already seen by
-- the owner before this feature existed.
UPDATE messages SET seen_at = created_at WHERE direction = 'in';
