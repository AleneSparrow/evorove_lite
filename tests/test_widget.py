import inspect
from datetime import timedelta, timezone
from html import unescape

import pytest

from app import chat, llm, notify, outreach, widget
from app.keys import store
from app.db import connect, now
from test_core import business, client, settings, signup


ORIGIN = 'https://shop.example'
OFFER = 'We recover missed calls for clinics. Fixed project, no invented discounts.'


def _with_contacts(ask):
    """Model stub: structured contacts only when the visitor actually wrote them."""

    def wrapped(system, user, *, purpose, business_id, schema=None, **kwargs):
        if purpose == 'contact_extract':
            folded = user.lower()
            if 'dana cole' in folded:
                name, email = 'Dana Cole', 'dana@clinic.example'
            elif 'jane rivera' in folded:
                name, email = 'Jane Rivera', 'jane@clinic.example'
            else:
                name, email = '', ''
            if 'dana@clinic.example' not in folded and 'jane@clinic.example' not in folded:
                email = ''
            return {
                'name': name,
                'email': email,
                'phone': '+1 305 555 0100' if '305 555 0100' in user else '',
                'preferred_contact': 'WhatsApp' if 'whatsapp' in folded else '',
                'contact_value': 'WhatsApp +1 305 555 0100' if 'whatsapp +1 305 555 0100' in folded else '',
            }
        return ask(system, user, purpose=purpose, business_id=business_id, schema=schema, **kwargs)

    return wrapped


def enable_widget(settings, sites='shop.example', enabled=1, notify_owner=0, accent='#ff4d1a'):
    bid = business(settings)['id']
    store(settings, bid, 'sk-ant-test-xxxx')
    key = widget.ensure_key(settings, bid)
    with connect(settings.db_path) as db:
        db.execute(
            'UPDATE businesses SET widget_sites=?,widget_enabled=?,widget_notify=?,widget_accent=?,'
            'offer_text=?,payment_link=?,sender_name=?,outreach_paused=0 WHERE id=?',
            (sites, enabled, notify_owner, accent, OFFER, 'https://pay.example.com/acme', 'Maya Chen',
             business(settings)['id']))
    return key


def post_chat(client, key, text, origin=ORIGIN, visitor='', ip='203.0.113.9'):
    return client.post('/widget/messages', data={'key': key, 'text': text, 'visitor': visitor},
                       headers={'Origin': origin, 'CF-Connecting-IP': ip})


def people_for(settings, bid=None):
    with connect(settings.db_path) as db:
        rows = db.execute('SELECT * FROM people WHERE business_id=? ORDER BY created_at,id',
                          (bid or business(settings)['id'],)).fetchall()
    return [dict(row) for row in rows]


def messages_for(settings, person_id):
    with connect(settings.db_path) as db:
        return [dict(row) for row in db.execute(
            'SELECT * FROM messages WHERE person_id=? ORDER BY created_at,id', (person_id,))]


@pytest.fixture
def brain(monkeypatch):
    calls = []

    def fake_reply(biz, who, message_row, *, settings=None, business_id=None):
        calls.append((biz['id'], who['id'], message_row['body'], message_row.get('channel')))
        assert business_id == biz['id']
        return ('ask_discovery', 'Yes. One location, and you can stop when the book is full.')

    monkeypatch.setattr(widget, 'reply_fn', fake_reply)
    fake_reply.calls = calls
    return fake_reply


def test_settings_shows_embed_line_and_copy_code(client, settings):
    signup(client)
    page = client.get('/app/settings')
    assert page.status_code == 200
    assert 'Chat on your website' in page.text
    assert 'Copy code' in page.text
    assert 'Allowed websites' in page.text
    assert 'Wix:' in page.text and 'Squarespace:' in page.text
    assert 'WordPress:' in page.text and 'Shopify:' in page.text
    assert 'Webflow:' in page.text and 'GoDaddy:' in page.text
    key = business(settings)['widget_key']
    assert key and key.startswith('pk_')
    snippet = unescape(page.text)
    assert '<script src="https://testserver/widget.js" data-key="' + key + '" async></script>' in snippet
    assert 'id="widget-preview"' in page.text
    assert 'name="widget_accent"' in page.text
    assert 'name="widget_chat_link"' in page.text
    assert 'Include a personal chat link in reply emails' in page.text


def test_same_origin_demo_can_omit_origin_header(client, settings, brain):
    signup(client)
    key = enable_widget(settings, sites='testserver')
    config = client.get('/widget/config?key=' + key, headers={'Referer': 'https://testserver/widget/demo'})
    assert config.status_code == 200
    assert config.json()['ok'] is True


def test_widget_without_origin_and_referer_is_refused(client, settings, brain):
    signup(client)
    key = enable_widget(settings, sites='testserver')
    config = client.get('/widget/config?key=' + key)
    assert config.status_code == 403
    assert config.json()['ok'] is False
    sent = client.post('/widget/messages', data={'key': key, 'text': 'Hello there'})
    assert sent.status_code == 403
    assert people_for(settings) == []
    assert brain.calls == []


def test_wrong_key_and_foreign_origin_are_refused(client, settings, brain):
    signup(client)
    key = enable_widget(settings)
    bad = post_chat(client, 'pk_not-a-real-key', 'Hello there')
    assert bad.status_code == 403
    assert bad.json()['ok'] is False
    foreign = post_chat(client, key, 'Hello there', origin='https://evil.example')
    assert foreign.status_code == 403
    empty = enable_widget(settings, sites='')
    silenced = post_chat(client, empty, 'Hello there')
    assert silenced.status_code == 403
    off = post_chat(client, enable_widget(settings, enabled=0), 'Hello there')
    assert off.status_code == 403
    assert people_for(settings) == []
    assert brain.calls == []


def test_rate_limit_and_length(client, settings, brain, monkeypatch):
    signup(client)
    key = enable_widget(settings)
    too_long = post_chat(client, key, 'x' * 2001)
    assert too_long.status_code == 400
    monkeypatch.setattr(widget, 'IP_HOUR', 1)
    first = post_chat(client, key, 'Can you start with one location?')
    assert first.status_code == 200
    second = post_chat(client, key, 'And another', visitor=first.json()['visitor'])
    assert second.status_code == 429
    assert 'wait' in second.json()['error']
    assert len(brain.calls) == 1


def test_reply_does_not_invent_a_price(client, settings, monkeypatch):
    signup(client)
    key = enable_widget(settings)
    calls = []

    def priced_llm(system, user, *, schema=None, purpose, business_id=None, **kwargs):
        calls.append({'purpose': purpose, 'business_id': business_id})
        if purpose == 'sales_analysis':
            return dict(outreach.ANALYSIS_FIELDS, problem='missed calls',
                        desired_outcome='same-day callbacks', ready=True)
        return {'body': 'We can do 20% off and it costs $99.'}

    monkeypatch.setattr(llm, 'ask', priced_llm)
    response = post_chat(client, key, 'How much is it? Send the link.')
    assert response.status_code == 200
    body = ' '.join(item['body'] for item in response.json()['messages'] if item['direction'] == 'out')
    assert '20%' not in body and '$99' not in body
    assert calls and all(item['business_id'] == business(settings)['id'] for item in calls)


def test_new_chat_creates_an_in_progress_card(client, settings, brain):
    signup(client)
    key = enable_widget(settings)
    response = post_chat(client, key, '  Can you start with one location?  ')
    assert response.status_code == 200
    payload = response.json()
    assert payload['ok'] is True
    assert payload['booking'] is False
    assert payload['payment_url'] in (None, '')
    rows = people_for(settings)
    assert len(rows) == 1
    person = rows[0]
    assert person['stage'] == 'in_progress'
    assert person['source_url'] == 'website-chat'
    assert '@' not in (person['email'] or '')
    assert 'visitor.invalid' not in (person['email'] or '')
    inbound, outbound = messages_for(settings, person['id'])
    assert inbound['channel'] == 'chat' and inbound['reply_processed'] == 1
    assert outbound['body'].startswith('Yes. One location')
    with connect(settings.db_path) as db:
        assert outreach.pending_replies(db, business(settings)['id']) == []
    board = client.get('/app')
    assert 'Website chat' in board.text
    card = client.get('/app/people/' + person['id'])
    assert 'Source: Website chat' in card.text
    assert 'Can you start with one location?' in card.text
    assert 'visitor.invalid' not in card.text


def test_email_in_chat_is_saved(client, settings, brain, monkeypatch):
    signup(client)
    key = enable_widget(settings)
    monkeypatch.setattr(widget, 'PERSON_GAP', timedelta(0))
    first = post_chat(client, key, 'Hi, we need callbacks the same day.')
    visitor = first.json()['visitor']
    second = post_chat(client, key, 'Reach me at dana@clinic.example please.', visitor=visitor)
    assert second.status_code == 200
    person = people_for(settings)[0]
    assert person['email'] == 'dana@clinic.example'


def test_businesses_are_isolated(client, settings, brain):
    signup(client)
    first_key = enable_widget(settings)
    first_bid = business(settings)['id']
    other = signup(client, email='other@example.com')
    assert other.status_code == 303
    with connect(settings.db_path) as db:
        other_id = db.execute("SELECT id FROM businesses WHERE id!=?", (first_bid,)).fetchone()[0]
        db.execute('UPDATE businesses SET widget_sites=?,widget_enabled=1,widget_key=? WHERE id=?',
                   ('other.example', widget.new_key(), other_id))
        other_key = db.execute('SELECT widget_key FROM businesses WHERE id=?', (other_id,)).fetchone()[0]
    mine = post_chat(client, first_key, 'Hello from the shop')
    theirs = post_chat(client, other_key, 'Hello from the other shop', origin='https://other.example')
    assert mine.status_code == 200 and theirs.status_code == 200
    assert [row['business_id'] for row in people_for(settings, first_bid)] == [first_bid]
    assert [row['business_id'] for row in people_for(settings, other_id)] == [other_id]


def test_offer_includes_payment_link(client, settings, monkeypatch):
    signup(client)
    key = enable_widget(settings)

    def offer_reply(biz, who, message_row, *, settings=None, business_id=None):
        return ('offer', 'Here is what I can put in front of you.')

    monkeypatch.setattr(widget, 'reply_fn', offer_reply)
    response = post_chat(client, key, 'Send the link please.')
    payload = response.json()
    assert payload['payment_url'].startswith('https://pay.example.com/acme')
    assert 'person_id' in payload['payment_url']
    person = people_for(settings)[0]
    assert person['stage'] == 'offer_made'


def test_owner_is_notified_of_a_new_chat(client, settings, brain, monkeypatch):
    signup(client)
    key = enable_widget(settings, notify_owner=1)
    sent = []

    def capture(settings_, recipient, subject, body):
        sent.append((recipient, subject, body))
        return True

    monkeypatch.setattr(notify, 'system_email', capture)
    response = post_chat(client, key, 'I want to talk about missed calls.')
    assert response.status_code == 200
    assert len(sent) == 1
    assert sent[0][0] == 'owner@example.com'
    assert sent[0][1] == 'New chat on your website'
    assert 'missed calls' not in sent[0][2]
    assert '/app?person=' in sent[0][2]


def test_no_key_leaves_inbound_for_when_a_key_arrives(client, settings, brain, monkeypatch):
    signup(client)
    key = enable_widget(settings)
    monkeypatch.setattr(chat, 'ai_ready', lambda *args, **kwargs: False)
    response = post_chat(client, key, 'Are you there?')
    assert response.status_code == 200
    assert "We'll reply by email shortly." in response.json()['notice']
    assert brain.calls == []
    inbound = messages_for(settings, people_for(settings)[0]['id'])[0]
    assert inbound['direction'] == 'in' and inbound['reply_processed'] == 0
    with connect(settings.db_path) as db:
        pending = outreach.pending_replies(db, business(settings)['id'])
    assert [row['id'] for row in pending] == [inbound['id']]


def test_widget_js_is_inert_without_a_key(client):
    script = client.get('/widget.js')
    assert script.status_code == 200
    text = script.text
    assert "if (!key) return" in text
    assert "attachShadow" in text
    assert "/static/widget.css" in text
    demo = client.get('/widget/demo')
    assert demo.status_code == 200
    assert 'Harbor Dental' in demo.text
    assert 'data-key' not in demo.text


def test_ask_requires_business_id():
    from app.llm import ask
    business_id = inspect.signature(ask).parameters['business_id']
    assert business_id.kind is inspect.Parameter.KEYWORD_ONLY
    assert business_id.default is inspect.Parameter.empty


def test_model_failure_leaves_inbound_for_email(client, settings, monkeypatch):
    signup(client)
    key = enable_widget(settings, notify_owner=1)
    monkeypatch.setattr(widget, 'PERSON_GAP', timedelta(0))
    sent = []

    def boom(system, user, *, schema=None, purpose, business_id=None, **kwargs):
        raise TimeoutError('model timeout')

    def capture(settings_, recipient, subject, body):
        sent.append((recipient, subject, body))
        return True

    monkeypatch.setattr(llm, 'ask', boom)
    monkeypatch.setattr(notify, 'system_email', capture)
    first = post_chat(client, key, 'Can you start with one location?')
    assert first.status_code == 200
    assert "We'll reply by email shortly." in first.json()['notice']
    person = people_for(settings)[0]
    inbound = messages_for(settings, person['id'])[0]
    assert inbound['direction'] == 'in' and inbound['reply_processed'] == 0
    with connect(settings.db_path) as db:
        pending = outreach.pending_replies(db, business(settings)['id'])
    assert [row['id'] for row in pending] == [inbound['id']]
    second = post_chat(client, key, 'Still there?', visitor=first.json()['visitor'])
    assert second.status_code == 200
    owners = [item for item in sent if item[1] == 'Chat could not reply']
    assert len(owners) == 1
    assert owners[0][0] == 'owner@example.com'


def test_widget_offers_the_same_slots_as_a_letter_and_books_one(client, settings, monkeypatch):
    from app import calendar
    from test_calendar import FakeGoogle, attach
    from test_chat import _busy_at, _freeze_calendar, _meeting_ask

    signup(client)
    key = enable_widget(settings)
    bid = business(settings)['id']
    attach(settings, bid, calendar_duration_min=60, calendar_buffer_min=0)
    fixed = _freeze_calendar(monkeypatch)
    google = FakeGoogle()
    monkeypatch.setattr('app.calendar.httpx.Client', lambda *args, **kwargs: google)
    monkeypatch.setattr(llm, 'ask', _with_contacts(_meeting_ask))
    monkeypatch.setattr(widget, 'PERSON_GAP', timedelta(0))
    opened = post_chat(client, key, "I'm Jane Rivera, jane@clinic.example")
    assert opened.status_code == 200
    assert opened.json()['booking'] is True
    assert '/book/' not in opened.json()['messages'][-1]['body']
    person = people_for(settings)[0]
    assert person['email'] == 'jane@clinic.example'
    assert person['name'] == 'Jane Rivera'
    with connect(settings.db_path) as db:
        biz = calendar.load_business(db, bid)
    open_before = calendar.open_slots(biz, [], now=fixed, count=3)
    taken = open_before[0]
    _busy_at(settings, bid, person['id'], taken['start'], taken['end'])
    with connect(settings.db_path) as db:
        expected = calendar.open_slots(biz, calendar.booked_busy(db, biz), now=fixed, count=3)
    offered = post_chat(client, key, 'Can we schedule a call?', visitor=opened.json()['visitor'])
    body = offered.json()['messages'][-1]['body']
    assert offered.json()['booking'] is True
    assert taken['label'] not in body
    assert '9:00 AM' not in body
    assert all(slot['label'] in body for slot in expected)
    assert body.count('/book/') == len(expected)
    letter = outreach.compose_reply(
        biz, person, 'Can we schedule a call?',
        dict(outreach.ANALYSIS_FIELDS, wants_meeting=True), outreach.BOOK_MEETING,
        llm=_meeting_ask, settings=settings, google=google, now_utc=fixed)
    assert all(slot['label'] in letter for slot in expected)
    assert taken['label'] not in letter
    booked = post_chat(client, key, '1', visitor=opened.json()['visitor'])
    assert 'You are booked' in booked.json()['messages'][-1]['body']
    with connect(settings.db_path) as db:
        rows = db.execute(
            "SELECT starts_at FROM meetings WHERE business_id=? AND id!='meet-taken'", (bid,)).fetchall()
    assert len(rows) == 1
    assert rows[0][0].startswith(expected[0]['start'].astimezone(timezone.utc).isoformat()[:19])
    assert google.created[0]['attendees'][0]['email'] == 'jane@clinic.example'
    assert google.params[0].get('sendUpdates') == 'all'
    assert 'jane@clinic.example' in google.created[0]['description']
    assert 'Name: Jane Rivera' in google.created[0]['description']
    assert '/app?person=' + person['id'] in google.created[0]['description']
    assert 'visitor.invalid' not in str(google.created)


def test_widget_hides_booking_when_the_calendar_is_not_connected(client, settings, monkeypatch):
    from app.db import ROOT
    from test_chat import _meeting_ask

    signup(client)
    key = enable_widget(settings)
    monkeypatch.setattr(llm, 'ask', _meeting_ask)
    monkeypatch.setattr(widget, 'PERSON_GAP', timedelta(0))
    # No calendar and an explicit call/meeting request is a handoff (same as
    # a letter, per reply_rules) -- that handoff still needs somewhere to go.
    monkeypatch.setattr('app.notify.system_email', lambda *a, **k: True)
    opened = post_chat(client, key, 'We miss calls and want this fixed.')
    offered = post_chat(client, key, 'Can we schedule a call?', visitor=opened.json()['visitor'])
    body = offered.json()['messages'][-1]['body']
    assert offered.json()['booking'] is False
    assert '/book/' not in body
    assert 'Calendar disconnected' not in body
    assert 'Calendar booking will appear' not in body
    assert 'Calendar booking will appear' not in (ROOT / 'app/static/widget.js').read_text()
    chosen = post_chat(client, key, '1', visitor=opened.json()['visitor'])
    assert 'You are booked' not in chosen.json()['messages'][-1]['body']
    with connect(settings.db_path) as db:
        assert db.execute('SELECT COUNT(*) FROM meetings').fetchone()[0] == 0


def test_widget_asks_for_email_before_it_offers_a_time(client, settings, monkeypatch):
    from app import calendar
    from test_calendar import FakeGoogle, attach
    from test_chat import _meeting_ask

    signup(client)
    key = enable_widget(settings)
    bid = business(settings)['id']
    attach(settings, bid)
    google = FakeGoogle()
    monkeypatch.setattr('app.calendar.httpx.Client', lambda *args, **kwargs: google)
    monkeypatch.setattr(llm, 'ask', _with_contacts(_meeting_ask))
    monkeypatch.setattr(widget, 'PERSON_GAP', timedelta(0))
    opened = post_chat(client, key, 'Can we schedule a call?')
    assert '/book/' not in opened.json()['messages'][-1]['body']
    asked = post_chat(client, key, 'Can we schedule a call?', visitor=opened.json()['visitor'])
    body = asked.json()['messages'][-1]['body']
    assert 'email' in body.lower()
    assert any(word in body.lower() for word in ('whatsapp', 'fastest', 'telegram', 'phone'))
    assert '/book/' not in body
    assert 'Calendar disconnected' not in body
    person = people_for(settings)[0]
    assert '@' not in (person['email'] or '')
    assert 'visitor.invalid' not in (person['email'] or '')
    with connect(settings.db_path) as db:
        stored = dict(db.execute('SELECT * FROM people WHERE id=?', (person['id'],)).fetchone())
        assert calendar.book(db, calendar.load_business(db, bid), stored, 'not-a-slot',
                             settings=settings, client=google) is None
        assert db.execute('SELECT COUNT(*) FROM meetings').fetchone()[0] == 0
    chosen = post_chat(client, key, '1', visitor=opened.json()['visitor'])
    assert 'You are booked' not in chosen.json()['messages'][-1]['body']
    assert google.created == []
    named = post_chat(client, key, "I'm Jane Rivera, jane@clinic.example", visitor=opened.json()['visitor'])
    person = people_for(settings)[0]
    assert person['email'] == 'jane@clinic.example'
    assert person['name'] == 'Jane Rivera'
    assert '/book/' in named.json()['messages'][-1]['body']
    assert 'visitor.invalid' not in named.json()['messages'][-1]['body']


def test_a_contact_mentioned_mid_chat_lands_on_the_card(client, settings, monkeypatch):
    signup(client)
    key = enable_widget(settings)
    monkeypatch.setattr(llm, 'ask', _with_contacts(lambda *args, **kwargs: {
        'body': 'Yes. One location, and you can stop when the book is full.'}))
    monkeypatch.setattr(widget, 'PERSON_GAP', timedelta(0))
    opened = post_chat(client, key, 'We miss calls after lunch.')
    person = people_for(settings)[0]
    assert person['name'] == 'Website visitor'
    assert '@' not in person['email']
    assert not person['phone'] and not person['preferred_contact']
    post_chat(
        client, key,
        "I'm Dana Cole. WhatsApp +1 305 555 0100 is fastest, and dana@clinic.example works too.",
        visitor=opened.json()['visitor'])
    person = people_for(settings)[0]
    assert person['name'] == 'Dana Cole'
    assert person['email'] == 'dana@clinic.example'
    assert person['phone'] == '+1 305 555 0100'
    assert person['preferred_contact'] == 'WhatsApp'
    assert person['contact_value'] == 'WhatsApp +1 305 555 0100'
    card = client.get('/app/people/' + person['id'])
    assert 'Dana Cole' in card.text
    assert 'dana@clinic.example' in card.text
    assert 'WhatsApp' in card.text
    assert '+1 305 555 0100' in card.text
    assert 'visitor.invalid' not in card.text


def test_whatsapp_without_an_email_still_books(client, settings, monkeypatch):
    from app import calendar
    from test_calendar import FakeGoogle, attach
    from test_chat import _freeze_calendar, _meeting_ask

    signup(client)
    key = enable_widget(settings, notify_owner=1)
    bid = business(settings)['id']
    attach(settings, bid, calendar_meeting_kind='google_meet')
    mailed = []
    monkeypatch.setattr('app.notify.system_email', lambda *args, **kwargs: mailed.append(args) or True)
    _freeze_calendar(monkeypatch)
    google = FakeGoogle()
    monkeypatch.setattr('app.calendar.httpx.Client', lambda *args, **kwargs: google)
    monkeypatch.setattr(llm, 'ask', _with_contacts(_meeting_ask))
    monkeypatch.setattr(widget, 'PERSON_GAP', timedelta(0))
    opened = post_chat(client, key, 'Can we schedule a call?')
    asked = post_chat(client, key, 'Can we schedule a call?', visitor=opened.json()['visitor'])
    question = asked.json()['messages'][-1]['body']
    assert 'email' in question.lower()
    assert any(word in question.lower() for word in ('whatsapp', 'fastest', 'telegram'))
    assert '/book/' not in question
    assert 'Calendar disconnected' not in question
    reached = post_chat(client, key, 'WhatsApp +1 305 555 0100', visitor=opened.json()['visitor'])
    person = people_for(settings)[0]
    assert person['preferred_contact'] == 'WhatsApp'
    assert person['phone'] == '+1 305 555 0100'
    assert '@' not in (person['email'] or '')
    offer = reached.json()['messages'][-1]['body']
    assert '/book/' in offer
    booked = post_chat(client, key, '1', visitor=opened.json()['visitor'])
    body = booked.json()['messages'][-1]['body']
    assert 'You are booked' in body
    assert 'invitation' not in body.lower()
    assert 'WhatsApp' in body
    assert 'https://meet.google.com/' in body
    assert 'Calendar disconnected' not in body
    assert 'visitor.invalid' not in body
    assert google.created and 'attendees' not in google.created[0]
    assert 'sendUpdates' not in google.params[0]
    description = google.created[0]['description']
    assert 'WhatsApp' in description and '+1 305 555 0100' in description
    assert '/app?person=' + person['id'] in description
    assert 'visitor.invalid' not in description
    with connect(settings.db_path) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM meetings WHERE business_id=? AND status='booked'", (bid,)).fetchone()[0] == 1
    notes = [item for item in mailed if item[2] == 'Meeting booked']
    assert len(notes) == 1
    assert 'WhatsApp' in notes[0][3] and '+1 305 555 0100' in notes[0][3]
    card = client.get('/app/people/' + person['id'])
    assert 'Meeting booked' in card.text and 'WhatsApp' in card.text
    assert 'Meetings booked' in client.get('/dashboard').text


def test_one_phone_books_without_a_name_or_email(client, settings, monkeypatch):
    from test_calendar import FakeGoogle, attach
    from test_chat import _freeze_calendar, _meeting_ask

    signup(client)
    key = enable_widget(settings)
    attach(settings, business(settings)['id'])
    _freeze_calendar(monkeypatch)
    google = FakeGoogle()
    monkeypatch.setattr('app.calendar.httpx.Client', lambda *args, **kwargs: google)
    monkeypatch.setattr(llm, 'ask', _with_contacts(_meeting_ask))
    monkeypatch.setattr(widget, 'PERSON_GAP', timedelta(0))
    opened = post_chat(client, key, 'Please call +1 305 555 0199')
    assert '/book/' not in opened.json()['messages'][-1]['body']
    person = people_for(settings)[0]
    assert person['name'] == 'Website visitor'
    assert '@' not in (person['email'] or '')
    assert person['phone'] == '+1 305 555 0199'
    offered = post_chat(client, key, 'Can we schedule a call?', visitor=opened.json()['visitor'])
    body = offered.json()['messages'][-1]['body']
    assert '/book/' in body
    assert 'any one of those is enough' not in body.lower()
    booked = post_chat(client, key, '1', visitor=opened.json()['visitor'])
    assert 'You are booked' in booked.json()['messages'][-1]['body']
    assert 'invitation' not in booked.json()['messages'][-1]['body'].lower()
    assert google.created and 'attendees' not in google.created[0]
    named = post_chat(client, key, "I'm Dana Cole")
    asked = post_chat(client, key, 'Can we schedule a call?', visitor=named.json()['visitor'])
    dana = [row for row in people_for(settings) if row['name'] == 'Dana Cole'][0]
    assert not dana['phone'] and '@' not in (dana['email'] or '')
    assert '/book/' not in asked.json()['messages'][-1]['body']
    assert 'email' in asked.json()['messages'][-1]['body'].lower()

