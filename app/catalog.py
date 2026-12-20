"""The parser's per-NAICS keyword catalog and hint dictionary (stage 3/4):
phrases found on real company sites, pushed by the parser over
/internal/parser/catalog and read by the industry picker (stage 5.3) for
keyword defaults and autocomplete suggestions. No LLM on either end.
"""
import json

from .db import now

MAX_HINTS = 20


def store(db, payload):
    """Replace the catalog wholesale with the parser's current snapshot --
    each push carries the parser's full state, not a diff, so a shrinking
    catalog (an industry that drops below the sufficiency threshold) is
    reflected correctly."""
    stamp = now()
    naics_rows = payload.get("naics") or {}
    hints = payload.get("hints") or []
    db.execute("DELETE FROM naics_keywords")
    db.execute("DELETE FROM keyword_hints")
    for code, entry in naics_rows.items():
        words = [str(w).strip() for w in entry.get("keywords") or [] if str(w).strip()]
        db.execute(
            "INSERT INTO naics_keywords (naics, keywords, seller_count, sufficient, updated_at) "
            "VALUES (?,?,?,?,?)",
            (code, json.dumps(words), int(entry.get("seller_count") or 0),
             1 if entry.get("sufficient") else 0, stamp),
        )
    for hint in hints:
        phrase = str(hint.get("phrase") or "").strip()
        if not phrase:
            continue
        db.execute(
            "INSERT INTO keyword_hints (phrase, site_count, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(phrase) DO UPDATE SET site_count=excluded.site_count, updated_at=excluded.updated_at",
            (phrase, int(hint.get("sites") or 0), stamp),
        )
    return {"naics": len(naics_rows), "hints": len(hints)}


def keywords_for(db, naics_code):
    """This industry's catalog defaults, or None if the parser hasn't
    reached it yet (-> the "insufficient data" empty state)."""
    if not naics_code:
        return None
    row = db.execute(
        "SELECT keywords, seller_count, sufficient FROM naics_keywords WHERE naics=?", (naics_code,)
    ).fetchone()
    if not row or not row["sufficient"]:
        return None
    return {"keywords": json.loads(row["keywords"]), "seller_count": row["seller_count"]}


def search_hints(db, query, limit=MAX_HINTS):
    needle = " ".join((query or "").casefold().split())
    if not needle:
        return []
    rows = db.execute(
        "SELECT phrase, site_count FROM keyword_hints WHERE lower(phrase) LIKE ? "
        "ORDER BY site_count DESC, phrase LIMIT ?",
        ("%" + needle.replace("%", "").replace("_", "") + "%", limit),
    ).fetchall()
    return [{"phrase": row["phrase"], "sites": row["site_count"]} for row in rows]
