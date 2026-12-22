-- The parser's per-NAICS keyword catalog and site-phrase hint dictionary
-- (stage 3/4): phrases actually found on crawled company sites, pushed
-- here periodically over /internal/parser/catalog. No LLM involved on
-- either side -- these are literal phrases with how many sites used them.
CREATE TABLE naics_keywords (
    naics TEXT PRIMARY KEY,
    keywords TEXT NOT NULL,          -- JSON array of phrases, most relevant first
    seller_count INTEGER NOT NULL DEFAULT 0,
    sufficient INTEGER NOT NULL DEFAULT 0,  -- 0/1: enough sellers crawled to trust these defaults
    updated_at TEXT NOT NULL
);

CREATE TABLE keyword_hints (
    phrase TEXT PRIMARY KEY,
    site_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
