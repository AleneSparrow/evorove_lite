-- Client mailbox via Gmail OAuth. The refresh token is Fernet-encrypted
-- (same cipher as SMTP/IMAP passwords). historyId is the Gmail read cursor;
-- reconnect_needed pauses sending until the owner clicks Connect Gmail again.
ALTER TABLE businesses ADD COLUMN gmail_address TEXT;
ALTER TABLE businesses ADD COLUMN gmail_refresh_token_enc TEXT;
ALTER TABLE businesses ADD COLUMN gmail_history_id TEXT;
ALTER TABLE businesses ADD COLUMN gmail_status TEXT;
ALTER TABLE businesses ADD COLUMN gmail_reconnect_notified_at TEXT;
ALTER TABLE messages ADD COLUMN gmail_thread_id TEXT;
