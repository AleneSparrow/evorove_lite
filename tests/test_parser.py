"""Contabo parser posts leads here; the board Leads tab reads people stage=cold."""
import json

from app.db import connect
from test_core import client, settings, signup, business  # noqa: F401


KEY = "parser-test-key-not-for-production"


def auth_settings(settings):
    settings.values["PARSER_SHARED_KEY"] = KEY
    return {"Authorization": "Bearer " + KEY}


def pro_job(settings, **fields):
    with connect(settings.db_path) as db:
        db.execute(
            "UPDATE businesses SET plan='pro', subscription_status='active', "
            "niche=?, search_keywords=?, lead_limit=?, company_website=?",
            (fields.get("niche", "561720"),  # Janitorial Services
             json.dumps(fields.get("keywords", ["medical clinic", "property management"])),
             fields.get("lead_limit", 40),
             fields.get("website", "https://acme.example")),
        )


def test_jobs_require_the_shared_key(client, settings):
    signup(client)
    pro_job(settings)
    assert client.get("/internal/parser/jobs").status_code == 503
    settings.values["PARSER_SHARED_KEY"] = KEY
    assert client.get("/internal/parser/jobs").status_code == 401
    assert client.get("/internal/parser/jobs", headers={"Authorization": "Bearer nope"}).status_code == 403


def test_jobs_list_pro_businesses_with_keywords(client, settings):
    signup(client)
    pro_job(settings)
    headers = auth_settings(settings)
    payload = client.get("/internal/parser/jobs", headers=headers).json()
    assert len(payload["jobs"]) == 1
    job = payload["jobs"][0]
    assert job["business_id"] == business(settings)["id"]
    assert job["naics"] == "561720"
    assert job["industry_title"] == "Janitorial Services"
    assert job["keywords"] == ["medical clinic", "property management"]
    assert job["lead_limit"] == 40
    assert job["exclude_domains"] == ["acme.example"]
    assert job["exclude_emails"] == []


def test_jobs_skip_when_no_keywords_or_zero_limit(client, settings):
    signup(client)
    pro_job(settings, keywords=[], lead_limit=40)
    headers = auth_settings(settings)
    assert client.get("/internal/parser/jobs", headers=headers).json() == {"jobs": []}
    pro_job(settings, keywords=["office cleaning"], lead_limit=None)
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET lead_limit=NULL")
    assert client.get("/internal/parser/jobs", headers=headers).json() == {"jobs": []}


def test_jobs_skip_businesses_without_an_active_pro_subscription(client, settings):
    signup(client)
    pro_job(settings)
    headers = auth_settings(settings)
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET plan='starter'")
    assert client.get("/internal/parser/jobs", headers=headers).json() == {"jobs": []}
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET plan='pro', subscription_status='cancelled', subscription_ends_at=NULL")
    assert client.get("/internal/parser/jobs", headers=headers).json() == {"jobs": []}


def test_jobs_lead_limit_is_remaining_after_leads_already_sent_by_the_parser(client, settings):
    signup(client)
    pro_job(settings, lead_limit=2)
    headers = auth_settings(settings)
    bid = business(settings)["id"]
    body = {"business_id": bid, "leads": [
        {"company": "A", "email": "a@a.example"}, {"company": "B", "email": "b@b.example"},
    ]}
    client.post("/internal/parser/leads", headers=headers, json=body)
    # Both slots used: the job must not be offered again at all.
    assert client.get("/internal/parser/jobs", headers=headers).json() == {"jobs": []}


def test_leads_are_capped_at_remaining_even_if_the_payload_sends_more(client, settings):
    signup(client)
    pro_job(settings, lead_limit=1)
    headers = auth_settings(settings)
    bid = business(settings)["id"]
    body = {"business_id": bid, "leads": [
        {"company": "A", "email": "a@a.example"}, {"company": "B", "email": "b@b.example"},
    ]}
    resp = client.post("/internal/parser/leads", headers=headers, json=body)
    assert resp.json() == {"accepted": 1, "skipped": 1}


def test_leads_never_default_pain_or_evidence_to_the_email_address(client, settings):
    signup(client)
    pro_job(settings)
    headers = auth_settings(settings)
    bid = business(settings)["id"]
    body = {"business_id": bid, "leads": [{"company": "A", "email": "a@a.example"}]}
    client.post("/internal/parser/leads", headers=headers, json=body)
    with connect(settings.db_path) as db:
        row = db.execute("SELECT pain, evidence_quote, lead_source FROM people WHERE business_id=?",
                          (bid,)).fetchone()
    assert row["pain"] == "" and row["evidence_quote"] == ""
    assert row["lead_source"] == "parser"


def test_leads_reject_suppressed_addresses(client, settings):
    signup(client)
    pro_job(settings)
    headers = auth_settings(settings)
    bid = business(settings)["id"]
    with connect(settings.db_path) as db:
        db.execute("INSERT INTO suppressions VALUES (?,?,?,?)",
                   (bid, "blocked@a.example", "bounce", "2026-01-01T00:00:00+00:00"))
    body = {"business_id": bid, "leads": [{"company": "A", "email": "blocked@a.example"}]}
    resp = client.post("/internal/parser/leads", headers=headers, json=body)
    assert resp.json() == {"accepted": 0, "skipped": 1}


def test_leads_require_an_active_pro_subscription(client, settings):
    signup(client)
    pro_job(settings)
    headers = auth_settings(settings)
    bid = business(settings)["id"]
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET plan='starter'")
    body = {"business_id": bid, "leads": [{"company": "A", "email": "a@a.example"}]}
    assert client.post("/internal/parser/leads", headers=headers, json=body).status_code == 403


def test_leads_land_on_the_leads_tab_and_duplicates_are_skipped(client, settings):
    signup(client)
    pro_job(settings)
    headers = auth_settings(settings)
    bid = business(settings)["id"]
    body = {
        "business_id": bid,
        "leads": [
            {"company": "Ridgeview Clinic", "industry": "Family medicine",
             "website": "https://ridgeview.example", "contact_name": "Maya Chen",
             "contact_role": "Director", "email": "frontdesk@ridgeview.example",
             "us_state": "TX", "pain": "Family clinic in Austin.",
             "evidence_quote": "frontdesk@ridgeview.example",
             "source_url": "https://ridgeview.example/contact"},
            {"company": "No Mail Inc", "email": ""},
        ],
    }
    first = client.post("/internal/parser/leads", headers=headers, json=body)
    assert first.status_code == 200 and first.json() == {"accepted": 1, "skipped": 1}
    again = client.post("/internal/parser/leads", headers=headers, json=body)
    assert again.json() == {"accepted": 0, "skipped": 2}
    page = client.get("/app").text
    assert "Ridgeview Clinic" in page
    assert "Leads <span class=\"count\">1</span>" in page
    jobs = client.get("/internal/parser/jobs", headers=headers).json()["jobs"][0]
    assert "frontdesk@ridgeview.example" in jobs["exclude_emails"]


# --- catalog push (stage 4) --------------------------------------------------------

def test_catalog_push_requires_the_shared_key(client, settings):
    signup(client)
    assert client.post("/internal/parser/catalog", json={}).status_code == 503
    settings.values["PARSER_SHARED_KEY"] = KEY
    assert client.post("/internal/parser/catalog", json={}).status_code == 401
    bad = {"Authorization": "Bearer nope"}
    assert client.post("/internal/parser/catalog", headers=bad, json={}).status_code == 403


def test_catalog_push_stores_keywords_and_hints_and_replaces_wholesale(client, settings):
    signup(client)
    headers = auth_settings(settings)
    first = {
        "naics": {
            "561720": {"keywords": ["office cleaning", "janitorial services"],
                       "seller_count": 12, "sufficient": True},
            "541511": {"keywords": ["custom software"], "seller_count": 3, "sufficient": False},
        },
        "hints": [{"phrase": "office cleaning", "sites": 12}, {"phrase": "window washing", "sites": 4}],
    }
    response = client.post("/internal/parser/catalog", headers=headers, json=first)
    assert response.status_code == 200 and response.json() == {"naics": 2, "hints": 2}
    ready = client.get("/app/settings/naics/561720/keywords").json()
    assert ready == {"keywords": ["office cleaning", "janitorial services"], "seller_count": 12}
    not_ready = client.get("/app/settings/naics/541511/keywords").json()
    assert not_ready == {"keywords": None}
    unknown = client.get("/app/settings/naics/000000/keywords").json()
    assert unknown == {"keywords": None}
    hits = client.get("/app/settings/keyword-hints", params={"q": "office"}).json()
    assert hits == [{"phrase": "office cleaning", "sites": 12}]
    # A later push is a full replacement, not a merge.
    second = {"naics": {}, "hints": [{"phrase": "window washing", "sites": 9}]}
    client.post("/internal/parser/catalog", headers=headers, json=second)
    assert client.get("/app/settings/naics/561720/keywords").json() == {"keywords": None}
    assert client.get("/app/settings/keyword-hints", params={"q": "office"}).json() == []
    assert client.get("/app/settings/keyword-hints", params={"q": "window"}).json() == \
        [{"phrase": "window washing", "sites": 9}]


def test_keyword_hints_require_login_and_empty_query_is_empty(client):
    assert client.get("/app/settings/keyword-hints", params={"q": "x"}).status_code == 303
    signup(client)
    assert client.get("/app/settings/keyword-hints", params={"q": ""}).json() == []
