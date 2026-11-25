ALTER TABLE businesses ADD COLUMN google_refresh_token_enc TEXT;
ALTER TABLE businesses ADD COLUMN google_calendar_id TEXT;
ALTER TABLE businesses ADD COLUMN google_calendar_summary TEXT;
ALTER TABLE businesses ADD COLUMN calendar_work_days TEXT NOT NULL DEFAULT '0,1,2,3,4';
ALTER TABLE businesses ADD COLUMN calendar_work_start TEXT NOT NULL DEFAULT '09:00';
ALTER TABLE businesses ADD COLUMN calendar_work_end TEXT NOT NULL DEFAULT '17:00';
ALTER TABLE businesses ADD COLUMN calendar_duration_min INTEGER NOT NULL DEFAULT 30;
ALTER TABLE businesses ADD COLUMN calendar_buffer_min INTEGER NOT NULL DEFAULT 15;
ALTER TABLE businesses ADD COLUMN calendar_timezone TEXT NOT NULL DEFAULT 'America/New_York';
ALTER TABLE businesses ADD COLUMN calendar_meeting_kind TEXT NOT NULL DEFAULT 'google_meet';
ALTER TABLE businesses ADD COLUMN calendar_location TEXT;
CREATE TABLE calendar_offers (
  id TEXT PRIMARY KEY,
  business_id TEXT NOT NULL REFERENCES businesses(id),
  person_id TEXT NOT NULL REFERENCES people(id),
  slots TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX calendar_offers_person ON calendar_offers(person_id, created_at);
