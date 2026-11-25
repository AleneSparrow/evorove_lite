CREATE TABLE calendar_book_links (
  token TEXT PRIMARY KEY,
  business_id TEXT NOT NULL REFERENCES businesses(id),
  person_id TEXT NOT NULL REFERENCES people(id),
  slot_token TEXT NOT NULL,
  created_at TEXT NOT NULL,
  used_at TEXT
);
CREATE INDEX calendar_book_links_person ON calendar_book_links(person_id, created_at);
