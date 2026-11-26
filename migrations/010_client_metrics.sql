ALTER TABLE businesses ADD COLUMN calendar_connected INTEGER NOT NULL DEFAULT 0;
CREATE TABLE meetings (id TEXT PRIMARY KEY, business_id TEXT NOT NULL REFERENCES businesses(id),
  person_id TEXT REFERENCES people(id),
  status TEXT NOT NULL CHECK (status IN ('booked','cancelled')) DEFAULT 'booked',
  created_at TEXT NOT NULL);
CREATE INDEX meetings_business_created ON meetings(business_id, created_at);
