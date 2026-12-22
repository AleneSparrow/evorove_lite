import re
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import chat, llm, notify, outreach
from app.keys import store
from app.db import ROOT, connect, migrate, now
from app.main import create_app
from app.settings import Settings

PAIN = "needle-pain-7f3c"
EMAIL = "prospect@harbor.example"
MOVE = "needle-move-9aa1"


@pytest.fixture
def settings(tmp_path):
    return Settings({"SECRET_KEY": "test-only-" * 6, "DB_PATH": str(tmp_path / "test.sqlite3"),
                     "APP_BASE_URL": "https://testserver"})


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings, scheduler_enabled=False), base_url="https://testserver",
                    follow_redirects=False) as client:
        yield client


def signup(client, email="owner@example.com", business_name="Harbor and Co"):
    token = re.search('name="csrf" value="([^"]+)"', client.get("/signup").text)[1]
    return client.post("/signup", data={"csrf": token, "email": email, "password": "long password 123",
                                        "business_name": business_name})


def business_row(settings):
    with connect(settings.db_path) as db:
        return dict(db.execute("SELECT * FROM businesses").fetchone())


def add_person(settings, business_id, person_id="p1", email=EMAIL, stage="in_progress"):
    stamp = now()
    with connect(settings.db_path) as db:
        db.execute(
            "INSERT INTO people(id,business_id,name,email,pain,evidence_quote,source_url,stage,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (person_id, business_id, "Sam Rivera", email, PAIN, "evidence quote", "https://harbor.example",
             stage, stamp, stamp))


def add_message(settings, person_id, direction, body, channel="email", move=None, stamp=None, processed=0):
    stamp = stamp or now()
    message_id = "m-" + direction + "-" + channel + "-" + str(abs(hash(body)))[:8]
    with connect(settings.db_path) as db:
        db.execute(
            "INSERT INTO messages(id,person_id,direction,body,move,created_at,channel,reply_processed) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (message_id, person_id, direction, body, move, stamp, channel, processed))
    return message_id


def open_chat(settings, client, paused=0):
    assert signup(client).status_code == 303
    business = business_row(settings)
    store(settings, business["id"], "sk-ant-test-xxxx")
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET sender_name=?, outreach_paused=? WHERE id=?",
                   ("Maya Chen", paused, business["id"]))
    add_person(settings, business["id"])
    business = business_row(settings)
    with connect(settings.db_path) as db:
        person = dict(db.execute("SELECT * FROM people WHERE id='p1'").fetchone())
    token = chat.token_for(settings, business["id"], person["id"])
    return business, person, token


def messages(settings, person_id="p1"):
    with connect(settings.db_path) as db:
        return [dict(row) for row in db.execute(
            "SELECT * FROM messages WHERE person_id=? ORDER BY created_at, id", (person_id,))]


def test_valid_token_shows_the_thread_and_hides_private_fields(client, settings):
    business, person, token = open_chat(settings, client)
    add_message(settings, person["id"], "out", "We help shops catch the calls they miss.", move=MOVE)
    add_message(settings, person["id"], "in", "What does one location cost?")
    page = client.get("/c/" + token)
    assert page.status_code == 200
    assert "Maya Chen" in page.text
    assert "We help shops catch the calls they miss." in page.text
    assert "What does one location cost?" in page.text
    assert "Email" in page.text
    assert "Powered by Evorove" in page.text
    assert EMAIL not in page.text
    assert PAIN not in page.text
    assert MOVE not in page.text
    assert "Traceback" not in page.text
    assert 'name="sig"' in page.text
    assert 'name="text"' in page.text
    assert "Maya Chen is typing…" in page.text
    assert "Evorove is typing" not in page.text


def test_bad_tokens_are_a_plain_404(client, settings, monkeypatch):
    business, person, token = open_chat(settings, client)
    add_message(settings, person["id"], "out", "Only this thread.")
    other = signup(client, email="other@example.com", business_name="Other Co")
    assert other.status_code == 303
    with connect(settings.db_path) as db:
        other_id = db.execute("SELECT id FROM businesses WHERE name='Other Co'").fetchone()[0]
    tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
    mismatched = chat.token_for(settings, other_id, person["id"])
    monkeypatch.setattr(chat, "TOKEN_MAX_AGE", -1)
    expired = chat.token_for(settings, business["id"], person["id"])
    for bad in (tampered, mismatched, expired, "not-a-token"):
        response = client.get("/c/" + bad)
        assert response.status_code == 404
        assert "Page not found" in response.text
        assert "Traceback" not in response.text
        assert "Only this thread." not in response.text


def test_post_stores_chat_and_returns_the_fragment(client, settings, monkeypatch):
    business, person, token = open_chat(settings, client)
    calls = []

    def fake_reply(biz, who, message_row, settings=None, business_id=None):
        calls.append((biz["id"], who["id"], message_row["body"], message_row["channel"]))
        assert business_id == biz["id"]
        return ("ask_discovery", "Yes. One location, and you can stop when the book is full.")

    monkeypatch.setattr(chat, "reply_fn", fake_reply)
    page = client.get("/c/" + token)
    sig = re.search('name="sig" value="([^"]+)"', page.text)[1]
    response = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "  Can you start with one location?  "},
                           headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "<!doctype" not in response.text.lower()
    assert "Can you start with one location?" in response.text
    assert "Yes. One location, and you can stop when the book is full." in response.text
    assert calls == [(business["id"], person["id"], "Can you start with one location?", "chat")]
    rows = messages(settings)
    inbound, outbound = rows
    assert inbound["direction"] == "in" and inbound["channel"] == "chat" and inbound["reply_processed"] == 1
    assert outbound["direction"] == "out" and outbound["channel"] == "chat"
    assert outbound["move"] == "ask_discovery"
    assert outbound["body"].startswith("Yes. One location")
    with connect(settings.db_path) as db:
        pending = outreach.pending_replies(db, business["id"])
    assert pending == []


def test_reply_reaches_the_model_without_patching_reply_fn(client, settings, monkeypatch):
    business, person, token = open_chat(settings, client)
    calls = []

    def fake_ask(system, user, *, schema=None, purpose, business_id=None, **kwargs):
        calls.append({"purpose": purpose, "business_id": business_id})
        return {"body": "Happy to start with one location."}

    monkeypatch.setattr(llm, "ask", fake_ask)
    page = client.get("/c/" + token)
    sig = re.search('name="sig" value="([^"]+)"', page.text)[1]
    response = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "Can you start with one location?"})
    assert response.status_code == 200
    assert "Happy to start with one location." in response.text
    assert calls and all(item["business_id"] == business["id"] for item in calls)
    # No fact backs this question's template, so the model writes the reply
    # itself -- rules classify, there is no separate analysis call anymore.
    assert {item["purpose"] for item in calls} >= {"sales_reply_fallback"}
    rows = messages(settings)
    assert rows[0]["direction"] == "in" and rows[0]["reply_processed"] == 1
    assert rows[1]["direction"] == "out"


@pytest.mark.parametrize("error", [
    TimeoutError("timed out"),
    RuntimeError("no credits"),
    RuntimeError("model down"),
])
def test_model_failure_pauses_and_leaves_inbound_for_email(client, settings, monkeypatch, error):
    business, person, token = open_chat(settings, client)
    monkeypatch.setattr(chat, "PERSON_GAP", timedelta(0))
    sent = []

    def boom(system, user, *, schema=None, purpose, business_id=None, **kwargs):
        raise error

    def capture(settings_, recipient, subject, body):
        sent.append((recipient, subject, body))
        return True

    monkeypatch.setattr(llm, "ask", boom)
    monkeypatch.setattr(notify, "system_email", capture)
    page = client.get("/c/" + token)
    sig = re.search('name="sig" value="([^"]+)"', page.text)[1]
    response = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "Can you start with one location?"})
    assert response.status_code == 200
    assert "We'll reply by email shortly." in unescape(response.text)
    rows = messages(settings)
    assert len(rows) == 1 and rows[0]["direction"] == "in" and rows[0]["reply_processed"] == 0
    with connect(settings.db_path) as db:
        pending = outreach.pending_replies(db, business["id"])
    assert [row["id"] for row in pending] == [rows[0]["id"]]
    again = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "Still there?"})
    assert again.status_code == 200
    owners = [item for item in sent if item[1] == "Chat could not reply"]
    assert len(owners) == 1
    assert owners[0][0] == "owner@example.com"
    assert person["email"] not in owners[0][2]


def test_pending_replies_still_sees_a_real_email(client, settings):
    business, person, token = open_chat(settings, client)
    add_message(settings, person["id"], "in", "Please call me tomorrow.", channel="chat", processed=1)
    email_id = add_message(settings, person["id"], "in", "Replying from my inbox.", channel="email", processed=0)
    with connect(settings.db_path) as db:
        pending = outreach.pending_replies(db, business["id"])
    assert [row["id"] for row in pending] == [email_id]
    assert client.get("/c/" + token).status_code == 200


def test_opt_out_stops_contact_and_hides_the_box(client, settings, monkeypatch):
    business, person, token = open_chat(settings, client)
    monkeypatch.setattr(chat, "reply_fn", lambda *args: (_ for _ in ()).throw(AssertionError("brain")))
    page = client.get("/c/" + token)
    sig = re.search('name="sig" value="([^"]+)"', page.text)[1]
    response = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "Please unsubscribe me"})
    assert response.status_code == 200
    assert "Understood. I'll leave it there." in unescape(response.text)
    assert 'name="text"' not in response.text
    with connect(settings.db_path) as db:
        stage = db.execute("SELECT stage FROM people WHERE id=?", (person["id"],)).fetchone()[0]
        suppressed = db.execute("SELECT reason FROM suppressions WHERE business_id=? AND email=?",
                                (business["id"], EMAIL)).fetchone()
    assert stage == "lost"
    assert suppressed[0] == "chat_opt_out"
    rows = messages(settings)
    assert len(rows) == 1 and rows[0]["direction"] == "in" and rows[0]["reply_processed"] == 1


@pytest.mark.parametrize("stage", ["done", "lost"])
def test_closed_stage_is_read_only(client, settings, monkeypatch, stage):
    _, person, token = open_chat(settings, client)
    with connect(settings.db_path) as db:
        db.execute("UPDATE people SET stage=? WHERE id=?", (stage, person["id"]))
    monkeypatch.setattr(chat, "reply_fn", lambda *args: (_ for _ in ()).throw(AssertionError("brain")))
    page = client.get("/c/" + token)
    assert page.status_code == 200
    assert 'name="text"' not in page.text
    response = client.post("/c/" + token + "/messages",
                           data={"sig": chat._form_token(settings, token), "text": "hello again"})
    assert response.status_code == 200
    assert "hello again" not in response.text
    assert messages(settings) == []


def test_paused_business_does_not_call_the_brain(client, settings, monkeypatch):
    _, _, token = open_chat(settings, client, paused=1)
    monkeypatch.setattr(chat, "reply_fn", lambda *args: (_ for _ in ()).throw(AssertionError("brain")))
    page = client.get("/c/" + token)
    assert "We'll reply by email shortly." in unescape(page.text)
    assert 'name="text"' not in page.text
    sig = chat._form_token(settings, token)
    response = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "Are you there?"})
    assert response.status_code == 200
    assert unescape(response.text).count("We'll reply by email shortly.") == 1
    assert 'name="text"' not in response.text
    rows = messages(settings)
    assert len(rows) == 1 and rows[0]["direction"] == "in" and rows[0]["channel"] == "chat"
    assert rows[0]["reply_processed"] == 1


def test_no_key_leaves_inbound_for_when_a_key_arrives(client, settings, monkeypatch):
    business, _, token = open_chat(settings, client)
    monkeypatch.setattr(chat, "ai_ready", lambda *args, **kwargs: False)
    monkeypatch.setattr(chat, "reply_fn", lambda *args: (_ for _ in ()).throw(AssertionError("brain")))
    page = client.get("/c/" + token)
    assert "We'll reply by email shortly." in unescape(page.text)
    assert 'name="text"' not in page.text
    sig = chat._form_token(settings, token)
    response = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "Are you there?"})
    assert response.status_code == 200
    rows = messages(settings)
    assert len(rows) == 1 and rows[0]["direction"] == "in" and rows[0]["reply_processed"] == 0
    with connect(settings.db_path) as db:
        pending = outreach.pending_replies(db, business["id"])
    assert [row["id"] for row in pending] == [rows[0]["id"]]


def test_rate_limit_returns_429_without_the_brain(client, settings, monkeypatch):
    business, person, token = open_chat(settings, client)
    monkeypatch.setattr(chat, "reply_fn", lambda *args: (_ for _ in ()).throw(AssertionError("brain")))
    page = client.get("/c/" + token)
    sig = re.search('name="sig" value="([^"]+)"', page.text)[1]
    recent = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    add_message(settings, person["id"], "in", "just now", channel="chat", stamp=recent, processed=1)
    gap = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "another"})
    assert gap.status_code == 429
    assert "Please wait a moment before sending another message." in gap.text
    assert len(messages(settings)) == 1

    with connect(settings.db_path) as db:
        db.execute("DELETE FROM messages")
    earlier = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    add_message(settings, person["id"], "in", "earlier", channel="chat", stamp=earlier, processed=1)
    monkeypatch.setattr(chat, "PERSON_HOUR", 1)
    hour = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "over the hour"})
    assert hour.status_code == 429
    assert len(messages(settings)) == 1

    with connect(settings.db_path) as db:
        db.execute("DELETE FROM messages")
    add_message(settings, person["id"], "in", "earlier", channel="chat", stamp=earlier, processed=1)
    monkeypatch.setattr(chat, "PERSON_HOUR", 30)
    monkeypatch.setattr(chat, "BUSINESS_HOUR", 1)
    business_cap = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "over the shop"})
    assert business_cap.status_code == 429
    assert len(messages(settings)) == 1
    assert business["id"]


def test_form_signature_and_origin(client, settings):
    _, _, token = open_chat(settings, client)
    missing = client.post("/c/" + token + "/messages", data={"text": "hello"})
    assert missing.status_code == 403
    wrong = client.post("/c/" + token + "/messages", data={"sig": "not-signed", "text": "hello"})
    assert wrong.status_code == 403
    page = client.get("/c/" + token)
    sig = re.search('name="sig" value="([^"]+)"', page.text)[1]
    evil = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "hello"},
                       headers={"Origin": "https://evil.example"})
    assert evil.status_code == 403
    null = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "hello"},
                       headers={"Origin": "null"})
    assert null.status_code == 403
    assert messages(settings) == []


def test_templates_have_no_inline_script_or_handlers():
    for name in ("chat.html", "chat_messages.html"):
        text = (ROOT / "app/templates" / name).read_text()
        assert "<style" not in text
        assert " style=" not in text
        assert re.search(r"<script(?![^>]*\bsrc=)", text) is None
        assert re.search(r"\son[a-zA-Z]+=", text) is None
        if name == "chat_messages.html":
            assert "{{ sender_name }} is typing…" in text


def test_migration_007_keeps_existing_messages(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    files = sorted((ROOT / "migrations").glob("*.sql"))
    channel_file = ROOT / "migrations" / "011_embed_widget.sql"
    assert channel_file.exists()
    earlier = [file for file in files if file.name < "011_embed_widget.sql"]
    with connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY)")
        for file in earlier:
            db.executescript(file.read_text())
            db.execute("INSERT INTO schema_migrations(name) VALUES (?)", (file.name,))
        stamp = now()
        db.execute("INSERT INTO businesses(id,name,created_at) VALUES ('b1','Northwind',?)", (stamp,))
        db.execute(
            "INSERT INTO people(id,business_id,email,pain,evidence_quote,source_url,created_at,updated_at) "
            "VALUES ('p1','b1','a@b.example','pain','quote','https://a.example',?,?)", (stamp, stamp))
        db.execute(
            "INSERT INTO messages(id,person_id,direction,body,created_at) VALUES ('m1','p1','out','Earlier email',?)",
            (stamp,))
    migrate(path)
    with connect(path) as db:
        row = dict(db.execute("SELECT body, channel, reply_processed FROM messages WHERE id='m1'").fetchone())
        applied = {name for (name,) in db.execute("SELECT name FROM schema_migrations")}
    assert row == {"body": "Earlier email", "channel": "email", "reply_processed": 0}
    assert applied == {file.name for file in files}
    assert "011_embed_widget.sql" in applied
    assert "017_widget_chat_link.sql" in applied
    assert "007_chat_channel.sql" not in applied
    assert channel_file.read_text().count("COMMIT") == 0
    assert Path(channel_file).read_text().count("COMMIT") == 0


def _meeting_ask(system, user, *, schema=None, purpose, business_id, **kwargs):
    if purpose == "sales_analysis":
        return dict(outreach.ANALYSIS_FIELDS, problem="missed calls",
                    desired_outcome="a time to talk", wants_meeting=True)
    return {"body": "Here are the next times that work."}


def _freeze_calendar(monkeypatch):
    from datetime import datetime as wall

    fixed = wall(2026, 11, 23, 13, 0, tzinfo=timezone.utc)

    class Frozen(wall):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is None else fixed.astimezone(tz)

    monkeypatch.setattr("app.calendar.datetime", Frozen)
    return fixed


def _busy_at(settings, business_id, person_id, start, end):
    with connect(settings.db_path) as db:
        db.execute(
            "INSERT INTO meetings(id,business_id,person_id,status,created_at,starts_at,ends_at,timezone) "
            "VALUES (?,?,?,'booked',?,?,?,?)",
            ("meet-taken", business_id, person_id, now(), start.astimezone(timezone.utc).isoformat(),
             end.astimezone(timezone.utc).isoformat(), "America/New_York"))


def test_chat_offers_the_same_slots_as_a_letter_and_books_one(client, settings, monkeypatch):
    from zoneinfo import ZoneInfo

    from app import calendar
    from test_calendar import FakeGoogle, attach

    business, person, token = open_chat(settings, client)
    attach(settings, business["id"], calendar_duration_min=60, calendar_buffer_min=0)
    fixed = _freeze_calendar(monkeypatch)
    google = FakeGoogle()
    monkeypatch.setattr("app.calendar.httpx.Client", lambda *args, **kwargs: google)
    monkeypatch.setattr(llm, "ask", _meeting_ask)
    monkeypatch.setattr(chat, "PERSON_GAP", timedelta(0))
    add_message(settings, person["id"], "out", "So I have it right?", move="confirm_need")
    ny = ZoneInfo("America/New_York")
    with connect(settings.db_path) as db:
        biz = calendar.load_business(db, business["id"])
    open_before = calendar.open_slots(biz, [], now=fixed, count=3)
    taken = open_before[0]
    _busy_at(settings, business["id"], person["id"], taken["start"], taken["end"])
    with connect(settings.db_path) as db:
        expected = calendar.open_slots(biz, calendar.booked_busy(db, biz), now=fixed, count=3)
    page = client.get("/c/" + token)
    sig = re.search('name="sig" value="([^"]+)"', page.text)[1]
    offered = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "Can we schedule a call?"})
    body = unescape(offered.text)
    assert offered.status_code == 200
    assert taken["label"] not in body
    assert "9:00 AM" not in body
    assert all(slot["label"] in body for slot in expected)
    assert body.count("/book/") == len(expected)
    letter = outreach.compose_reply(
        biz, person, "Can we schedule a call?",
        dict(outreach.ANALYSIS_FIELDS, wants_meeting=True), outreach.BOOK_MEETING,
        llm=_meeting_ask, settings=settings, google=google, now_utc=fixed)
    assert all(slot["label"] in letter for slot in expected)
    assert taken["label"] not in letter
    with connect(settings.db_path) as db:
        stored = {row[0] for row in db.execute("SELECT token FROM calendar_book_links")}
    assert all(url.rsplit("/", 1)[-1] in stored for url in re.findall(r"https://testserver/book/\S+", body))
    booked = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "1"})
    assert "You are booked" in unescape(booked.text)
    with connect(settings.db_path) as db:
        rows = db.execute(
            "SELECT starts_at FROM meetings WHERE business_id=? AND id!='meet-taken'",
            (business["id"],)).fetchall()
    assert len(rows) == 1
    assert rows[0][0].startswith(expected[0]["start"].astimezone(timezone.utc).isoformat()[:19])


def test_chat_hides_booking_when_the_calendar_is_not_connected(client, settings, monkeypatch):
    business, person, token = open_chat(settings, client)
    monkeypatch.setattr(llm, "ask", _meeting_ask)
    monkeypatch.setattr(chat, "PERSON_GAP", timedelta(0))
    # No calendar and an explicit call/meeting request is a handoff (same as
    # a letter, per reply_rules) -- that handoff still needs somewhere to go.
    monkeypatch.setattr("app.notify.system_email", lambda *a, **k: True)
    add_message(settings, person["id"], "out", "So I have it right?", move="confirm_need")
    page = client.get("/c/" + token)
    sig = re.search('name="sig" value="([^"]+)"', page.text)[1]
    offered = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "Can we schedule a call?"})
    body = unescape(offered.text)
    assert "/book/" not in body
    assert "Calendar disconnected" not in body
    assert "Calendar booking will appear" not in body
    chosen = client.post("/c/" + token + "/messages", data={"sig": sig, "text": "1"})
    assert "You are booked" not in unescape(chosen.text)
    with connect(settings.db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM meetings WHERE business_id=?", (business["id"],)).fetchone()[0] == 0

