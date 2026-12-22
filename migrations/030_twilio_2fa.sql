-- Two-step sign-in by SMS (2026-12 redesign): a one-time code, its purpose
-- ('enable', confirming a new phone, or 'login', a new-device challenge),
-- and a hash of trusted devices so the code is not asked for every time.
CREATE TABLE twofa_codes (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    code_hash TEXT NOT NULL,
    purpose TEXT NOT NULL CHECK (purpose IN ('enable', 'login')),
    phone TEXT,
    expires_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    used INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_twofa_codes_user ON twofa_codes(user_id);

CREATE TABLE trusted_devices (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    device_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_trusted_devices_lookup ON trusted_devices(user_id, device_hash);
