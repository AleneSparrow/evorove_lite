-- Sales reply logic fixes: price rule, service area, follow-ups, domain stoplist,
-- email validity, referrals.
ALTER TABLE businesses ADD COLUMN service_area TEXT;
ALTER TABLE businesses ADD COLUMN price_rule TEXT;
ALTER TABLE people ADD COLUMN email_status TEXT NOT NULL DEFAULT 'ok';
ALTER TABLE people ADD COLUMN referral_of TEXT;
ALTER TABLE people ADD COLUMN referral_note TEXT;
CREATE TABLE follow_ups (
  id TEXT PRIMARY KEY,
  business_id TEXT NOT NULL REFERENCES businesses(id),
  person_id TEXT NOT NULL REFERENCES people(id),
  due_at TEXT NOT NULL,
  reason TEXT,
  created_at TEXT NOT NULL,
  sent_at TEXT
);
CREATE INDEX idx_follow_ups_due ON follow_ups(business_id, due_at);
CREATE TABLE domain_stoplist (
  business_id TEXT NOT NULL,
  domain TEXT NOT NULL,
  reason TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (business_id, domain)
);
