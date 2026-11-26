ALTER TABLE meetings ADD COLUMN starts_at TEXT;
ALTER TABLE meetings ADD COLUMN ends_at TEXT;
ALTER TABLE meetings ADD COLUMN timezone TEXT;
ALTER TABLE meetings ADD COLUMN google_event_id TEXT;
ALTER TABLE meetings ADD COLUMN meet_link TEXT;
ALTER TABLE meetings ADD COLUMN location TEXT;
CREATE INDEX meetings_person_starts ON meetings(person_id, starts_at);
