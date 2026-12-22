-- The old niche column held a free-text slug from niches.json (e.g.
-- 'commercial-cleaning'). The catalog is now NAICS 2022 6-digit codes, so
-- no existing value is valid under the new scheme. Reset it; the owner's
-- search_keywords are untouched and still work without a chosen industry.
UPDATE businesses SET niche = NULL;
