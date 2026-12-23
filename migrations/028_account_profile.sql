-- The new /account page (2026-12 redesign): the owner's own profile, a
-- second login email, and a token for confirming an email change -- on
-- `users`, not `businesses`, since these describe the person signing in.
ALTER TABLE users ADD COLUMN display_name TEXT;
ALTER TABLE users ADD COLUMN timezone TEXT;
ALTER TABLE users ADD COLUMN photo_path TEXT;
ALTER TABLE users ADD COLUMN phone TEXT;
ALTER TABLE users ADD COLUMN twofa_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE users ADD COLUMN product_news_opt_in INTEGER NOT NULL DEFAULT 0;

CREATE TABLE user_emails (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    email TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_user_emails_user ON user_emails(user_id);

-- One row per pending email change or addition, confirmed by following the
-- link mailed to the NEW address. kind is 'change' (replaces the primary
-- sign-in email) or 'add' (becomes a second sign-in email once confirmed).
CREATE TABLE email_changes (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    new_email TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('change', 'add')),
    expires_at TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);
