"""Outbound parser ingest. Bearer PARSER_SHARED_KEY, no public UI, no CSRF form."""
import sqlite3
from uuid import uuid4

from fastapi import APIRouter, Header, HTTPException, Request

from . import business_setup
from .db import connect, now

router = APIRouter(prefix="/internal/parser", tags=["parser"])


def _key(request: Request):
    return (request.app.state.settings.get("PARSER_SHARED_KEY") or "").strip()


def _auth(request: Request, authorization: str | None):
    expected = _key(request)
    if not expected:
        raise HTTPException(503, "Parser key is not configured")
    token = authorization or ""
    if not token.lower().startswith("bearer "):
        raise HTTPException(401, "Missing parser key")
    if token.split(" ", 1)[1].strip() != expected:
        raise HTTPException(403, "Bad parser key")


@router.get("/jobs")
def jobs(request: Request, authorization: str | None = Header(default=None)):
    _auth(request, authorization)
    settings = request.app.state.settings
    out = []
    with connect(settings.db_path) as db:
        rows = db.execute(
            "SELECT id, name, niche, search_keywords, lead_limit, company_website FROM businesses "
            "WHERE lead_limit IS NOT NULL AND lead_limit > 0"
        ).fetchall()
        for row in rows:
            words = business_setup.stored_keywords(row)
            if not words:
                continue
            chosen = business_setup.niche(row["niche"])
            people = db.execute(
                "SELECT lower(email) FROM people WHERE business_id=?", (row["id"],)
            ).fetchall()
            suppressed = db.execute(
                "SELECT lower(email) FROM suppressions WHERE business_id=?", (row["id"],)
            ).fetchall()
            sent = db.execute(
                "SELECT lower(p.email) FROM people p JOIN messages m ON m.person_id=p.id "
                "WHERE p.business_id=? AND m.direction='out'", (row["id"],)
            ).fetchall()
            emails = sorted({r[0] for r in list(people) + list(suppressed) + list(sent) if r[0]})
            domain = ""
            site = (row["company_website"] or "").strip()
            if site:
                from urllib.parse import urlparse
                host = urlparse(site if "://" in site else "https://" + site).hostname or ""
                domain = host[4:] if host.startswith("www.") else host
            out.append({
                "business_id": row["id"],
                "naics": row["niche"] or "",
                "industry_title": chosen["label"] if chosen else "",
                "keywords": words,
                "lead_limit": row["lead_limit"],
                "exclude_emails": emails,
                "exclude_domains": [domain] if domain else [],
            })
    return {"jobs": out}


@router.post("/leads")
def ingest_leads(payload: dict, request: Request, authorization: str | None = Header(default=None)):
    _auth(request, authorization)
    settings = request.app.state.settings
    business_id = payload.get("business_id")
    leads = payload.get("leads") or []
    if not business_id:
        raise HTTPException(400, "business_id required")
    accepted, skipped = 0, 0
    stamp = now()
    with connect(settings.db_path) as db:
        exists = db.execute("SELECT 1 FROM businesses WHERE id=?", (business_id,)).fetchone()
        if not exists:
            raise HTTPException(400, "business not found")
        for item in leads:
            email = (item.get("email") or "").strip().lower()
            if not email or "@" not in email:
                skipped += 1
                continue
            quote = item.get("evidence_quote") or email
            source = item.get("source_url") or item.get("website") or ""
            pain = item.get("pain") or quote
            try:
                db.execute(
                    "INSERT INTO people (id,business_id,name,role,email,company,website,us_state,industry,"
                    "pain,evidence_quote,source_url,stage,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (str(uuid4()), business_id, item.get("name") or item.get("contact_name") or "",
                     item.get("role") or item.get("contact_role") or "", email,
                     item.get("company") or "", item.get("website") or "",
                     item.get("us_state") or "", item.get("industry") or "",
                     pain, quote, source, "cold", stamp, stamp),
                )
                accepted += 1
            except sqlite3.IntegrityError:
                skipped += 1
    return {"accepted": accepted, "skipped": skipped}
