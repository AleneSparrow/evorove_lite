ALTER TABLE businesses ADD COLUMN trial_ends_at TEXT;
CREATE TABLE trial_claims (
  claim_key TEXT PRIMARY KEY,
  business_id TEXT NOT NULL,
  claimed_at TEXT NOT NULL
);
