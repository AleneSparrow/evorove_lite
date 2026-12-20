"""Outbound parser ingest. Bearer PARSER_SHARED_KEY, no public UI, no CSRF form."""
import secrets
import sqlite3
from uuid import uuid4

from fastapi import APIRouter, Header, HTTPException, Request

from . import billing, business_setup, catalog
from .db import connect, now

router = APIRouter(prefix="/internal/parser", tags=["parser"])

LEAD_SOURCE = "parser"


def _key(request: Request):
    return (request.app.state.settings.get("PARSER_SHARED_KEY") or "").strip()


def _auth(request: Request, authorization: str | None):
    expected = _key(request)
    if not expected:
        raise HTTPException(503, "Parser key is not configured")
    token = authorization or ""
    if not token.lower().startswith("bearer "):
        raise HTTPException(401, "Missing parser key")
    provided = token.split(" ", 1)[1].strip()
    if not secrets.compare_digest(provided, expected):
        raise HTTPException(403, "Bad parser key")


def _parser_leads_sent(db, business_id):
    return db.execute(
        "SELECT count(*) FROM people WHERE business_id=? AND lead_source=?", (business_id, LEAD_SOURCE)
    ).fetchone()[0]


def _remaining(db, business_id, lead_limit):
    """How many more leads this business may still receive from the parser --
    its configured cap minus what the parser has already sent it, never the
    cap alone (the owner's lead_limit is a lifetime/plan total, not a per-run
    batch size)."""
    if not lead_limit or lead_limit <= 0:
        return 0
    return max(0, lead_limit - _parser_leads_sent(db, business_id))


@router.get("/jobs")
def jobs(request: Request, authorization: str | None = Header(default=None)):
    _auth(request, authorization)
    settings = request.app.state.settings
    out = []
    with connect(settings.db_path) as db:
        rows = db.execute(
            "SELECT * FROM businesses WHERE lead_limit IS NOT NULL AND lead_limit > 0"
        ).fetchall()
        for row in rows:
            if not billing.can_search(row, settings=settings):
                continue
            remaining = _remaining(db, row["id"], row["lead_limit"])
            if remaining <= 0:
                continue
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
                "lead_limit": remaining,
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
        business = db.execute("SELECT * FROM businesses WHERE id=?", (business_id,)).fetchone()
        if not business:
            raise HTTPException(400, "business not found")
        if not billing.can_search(business, settings=settings):
            raise HTTPException(403, "Lead search requires an active Pro subscription")
        remaining = _remaining(db, business_id, business["lead_limit"] or 0)
        suppressed = {r[0] for r in db.execute(
            "SELECT lower(email) FROM suppressions WHERE business_id=?", (business_id,)).fetchall()}
        for item in leads:
            if remaining <= 0:
                skipped += 1
                continue
            email = (item.get("email") or "").strip().lower()
            if not email or "@" not in email:
                skipped += 1
                continue
            if email in suppressed:
                skipped += 1
                continue
            quote = item.get("evidence_quote") or ""
            source = item.get("source_url") or item.get("website") or ""
            pain = item.get("pain") or ""
            try:
                db.execute(
                    "INSERT INTO people (id,business_id,name,role,email,company,website,us_state,industry,"
                    "pain,evidence_quote,source_url,stage,lead_source,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (str(uuid4()), business_id, item.get("name") or item.get("contact_name") or "",
                     item.get("role") or item.get("contact_role") or "", email,
                     item.get("company") or "", item.get("website") or "",
                     item.get("us_state") or "", item.get("industry") or "",
                     pain, quote, source, "cold", LEAD_SOURCE, stamp, stamp),
                )
                accepted += 1
                remaining -= 1
            except sqlite3.IntegrityError:
                skipped += 1
    return {"accepted": accepted, "skipped": skipped}


@router.post("/catalog")
def push_catalog(payload: dict, request: Request, authorization: str | None = Header(default=None)):
    """The parser's periodic push of its current per-NAICS keyword catalog
    and site-phrase hint dictionary (stage 4). Outbound only from the
    parser's side -- this cabinet never calls back into the parser."""
    _auth(request, authorization)
    settings = request.app.state.settings
    with connect(settings.db_path) as db:
        counts = catalog.store(db, payload)
    return counts
