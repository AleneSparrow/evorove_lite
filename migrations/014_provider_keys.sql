CREATE TABLE provider_keys (
  business_id TEXT NOT NULL REFERENCES businesses(id),
  provider TEXT NOT NULL,
  key_encrypted TEXT NOT NULL,
  last4 TEXT NOT NULL,
  status TEXT NOT NULL,
  checked_at TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (business_id, provider)
);
CREATE INDEX provider_keys_status ON provider_keys(status);
