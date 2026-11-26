"""Screenshots: the contact question, the card, and a booking with no email."""
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import expect

from app import chat, llm
from app.db import connect, now
from app.keys import store
from app.people_card import placeholder_email
from tests.browser.test_forms import register

SHOTS = Path(__file__).resolve().parents[2] / 'docs' / 'screenshots'


def _send(page, text, wait_for):
    page.locator('#chat-text').fill(text)
    page.get_by_role('button', name='Send', exact=True).click()
    expect(page.locator('#thread')).to_contain_text(wait_for, timeout=10000)


def _contacts(ask):
    def wrapped(system, user, *, purpose, business_id, schema=None, **kwargs):
        if purpose == 'contact_extract':
            folded = user.lower()
            return {
                'name': '',
                'email': '',
                'phone': '+1 305 555 0100' if '305 555 0100' in user else '',
                'preferred_contact': 'WhatsApp' if 'whatsapp' in folded else '',
                'contact_value': 'WhatsApp +1 305 555 0100' if 'whatsapp +1 305 555 0100' in folded else '',
            }
        return ask(system, user, purpose=purpose, business_id=business_id, schema=schema, **kwargs)
    return wrapped


def test_contact_question_card_and_booking_without_email(page, live_app, monkeypatch):
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from test_calendar import FakeGoogle, attach
    from test_chat import _freeze_calendar, _meeting_ask

    base, settings, _ = live_app
    register(page, base)
    with connect(settings.db_path) as db:
        bid = db.execute("SELECT business_id FROM users WHERE email='browser@example.com'").fetchone()[0]
    store(settings, bid, 'sk-ant-test-xxxx')
    attach(settings, bid, calendar_duration_min=60, calendar_buffer_min=0)
    with connect(settings.db_path) as db:
        db.execute(
            'UPDATE businesses SET outreach_paused=0, sender_name=?, postal_address=?, offer_text=?, widget_notify=1 '
            'WHERE id=?',
            ('Maya Chen', '123 Test Street, Austin TX 78701', 'We recover missed calls for clinics.', bid))
        person_id = str(uuid4())
        stamp = now()
        db.execute(
            'INSERT INTO people(id,business_id,name,email,pain,evidence_quote,source_url,stage,created_at,updated_at) '
            "VALUES (?,?,?,?,?,?,?,'in_progress',?,?)",
            (person_id, bid, 'Website visitor', placeholder_email(person_id),
             'Website chat visitor', 'Website chat visitor', 'website-chat', stamp, stamp))
    monkeypatch.setattr('app.calendar.httpx.Client', lambda *args, **kwargs: FakeGoogle())
    monkeypatch.setattr(llm, 'ask', _contacts(_meeting_ask))
    monkeypatch.setattr(chat, 'PERSON_GAP', timedelta(0))
    _freeze_calendar(monkeypatch)
    url = base + '/c/' + chat.token_for(settings, bid, person_id)
    page.goto(url)
    expect(page.get_by_role('heading', name='Maya Chen')).to_be_visible()
    _send(page, 'Can we schedule a call?', 'Can we schedule a call?')
    expect(page.locator('.chat-bubble.out')).to_have_count(1)
    _send(page, 'Can we schedule a call?', 'email')
    expect(page.locator('#thread')).not_to_contain_text('/book/')
    expect(page.locator('#thread')).not_to_contain_text('Calendar disconnected')
    page.screenshot(path=str(SHOTS / 'chat-contact-ask-desktop.png'), full_page=True)
    _send(page, 'WhatsApp +1 305 555 0100', 'WhatsApp +1 305 555 0100')
    _send(page, '1', 'You are booked')
    last = page.locator('.chat-bubble.out').last
    expect(last).to_contain_text('You are booked')
    expect(last).to_contain_text('WhatsApp')
    expect(last).not_to_contain_text('invitation')
    expect(last).not_to_contain_text('Calendar disconnected')
    page.locator('#thread').evaluate('node => { node.scrollTop = node.scrollHeight }')
    page.screenshot(path=str(SHOTS / 'chat-booked-no-email-desktop.png'), full_page=True)
    page.goto(base + '/app?person=' + person_id)
    expect(page.locator('#person-pane')).to_contain_text('Meeting booked')
    expect(page.locator('#person-pane')).to_contain_text('WhatsApp')
    expect(page.locator('#person-pane')).to_contain_text('+1 305 555 0100')
    expect(page.locator('#person-pane')).not_to_contain_text('visitor.invalid')
    page.screenshot(path=str(SHOTS / 'person-contacts-desktop.png'), full_page=True)
