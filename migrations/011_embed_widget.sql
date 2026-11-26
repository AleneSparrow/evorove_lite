ALTER TABLE messages ADD COLUMN channel TEXT NOT NULL DEFAULT 'email';
ALTER TABLE businesses ADD COLUMN widget_key TEXT;
ALTER TABLE businesses ADD COLUMN widget_sites TEXT NOT NULL DEFAULT '';
ALTER TABLE businesses ADD COLUMN widget_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE businesses ADD COLUMN widget_accent TEXT NOT NULL DEFAULT '#ff4d1a';
ALTER TABLE businesses ADD COLUMN widget_notify INTEGER NOT NULL DEFAULT 0;
CREATE UNIQUE INDEX IF NOT EXISTS businesses_widget_key ON businesses(widget_key) WHERE widget_key IS NOT NULL;
