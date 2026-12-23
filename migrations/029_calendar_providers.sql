-- Calendar providers beyond Google (2026-12 redesign): which one is in use,
-- plus per-provider connection state. calendar_connected (existing column)
-- stays the one generic "is a calendar hooked up" flag every provider sets.
ALTER TABLE businesses ADD COLUMN calendar_provider TEXT;

ALTER TABLE businesses ADD COLUMN outlook_cal_address TEXT;
ALTER TABLE businesses ADD COLUMN outlook_cal_refresh_token_enc TEXT;
ALTER TABLE businesses ADD COLUMN outlook_cal_status TEXT;

ALTER TABLE businesses ADD COLUMN apple_cal_address TEXT;
ALTER TABLE businesses ADD COLUMN apple_cal_password_enc TEXT;
ALTER TABLE businesses ADD COLUMN apple_cal_url TEXT;

ALTER TABLE businesses ADD COLUMN calendly_token_enc TEXT;
ALTER TABLE businesses ADD COLUMN calendly_scheduling_url TEXT;

UPDATE businesses SET calendar_provider = 'google' WHERE calendar_connected = 1;
