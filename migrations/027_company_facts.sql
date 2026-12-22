-- Step 5 (settings "Your materials"): uploaded files/links, the facts
-- extracted from them once by the model, and questions a rule recognized
-- but could not answer because the fact was missing.
CREATE TABLE materials (
    id TEXT PRIMARY KEY,
    business_id TEXT NOT NULL REFERENCES businesses(id),
    kind TEXT NOT NULL,
    filename TEXT,
    path TEXT,
    url TEXT,
    content_type TEXT,
    size_bytes INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_materials_business ON materials(business_id);

CREATE TABLE company_facts (
    id TEXT PRIMARY KEY,
    business_id TEXT NOT NULL REFERENCES businesses(id),
    material_id TEXT REFERENCES materials(id),
    category TEXT NOT NULL,
    question TEXT,
    answer TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_company_facts_business_category ON company_facts(business_id, category);

CREATE TABLE missing_facts (
    id TEXT PRIMARY KEY,
    business_id TEXT NOT NULL REFERENCES businesses(id),
    person_id TEXT REFERENCES people(id),
    category TEXT NOT NULL,
    asked_by TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_missing_facts_business ON missing_facts(business_id);
