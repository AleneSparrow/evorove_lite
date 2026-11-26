ALTER TABLE people ADD COLUMN phone TEXT;
ALTER TABLE people ADD COLUMN preferred_contact TEXT;
ALTER TABLE people ADD COLUMN contact_value TEXT;
UPDATE people SET email = 'id:' || id WHERE lower(email) LIKE '%@visitor.invalid';
