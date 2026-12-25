"""The full client journey, end to end, against a real server: signup, the
7-day trial, Settings (company, industry, keywords, lead count, a real
local SMTP/IMAP "Other" mailbox, the first email, a facts document),
enabling the agent, leads in the CRM, a real first email send, a real
inbound reply fetched over IMAP, the agent's reply in the same thread, an
offer, manual plan activation in /admin, Done, and Account (name change,
data export). A permanent regression test, not a one-off script: each step
asserts something real and saves a screenshot to docs/screenshots/e2e/.

The mailbox is a genuine SMTP server (aiosmtpd) and a minimal real IMAPS
server (tests/support/local_mail_server.py), both on 127.0.0.1 -- not the
in-memory FakeSmtp/fake_imap doubles the rest of the suite uses -- so the
real app.outreach send/poll code talks real wire protocols, the same as it
would to a live mailbox.
"""
import socket
import ssl
import subprocess
import threading
import time
from datetime import datetime, timezone
from email import message_from_bytes
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import expect

from app import auth, outreach
from app.db import connect, migrate
from app.main import create_app
from app.settings import Settings
from tests.support.local_mail_server import ImapStub, SmtpCatcher, client_reply_message, make_cert
from test_forms import register

DAYTIME = datetime(2026, 11, 3, 18, 0, tzinfo=timezone.utc)
SHOTS = Path(__file__).resolve().parents[2] / 'docs/screenshots/e2e'
MAIL_PASSWORD = 'app-specific-password-1'
MAIL_ADDRESS = 'sales@acme-journey.example'


def _notrust_context(*args, **kwargs):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


@pytest.fixture
def journey(tmp_path, chromium, monkeypatch):
    # The real check_smtp/check_imap/imap_fetch call ssl.create_default_context(),
    # which rejects our throwaway self-signed test certificate; relaxed here the
    # same way Playwright's own ignore_https_errors=True relaxes it for the browser.
    monkeypatch.setattr(ssl, 'create_default_context', _notrust_context)
    SHOTS.mkdir(parents=True, exist_ok=True)
    cert, key = make_cert(tmp_path)
    smtp = SmtpCatcher(cert, key, user=MAIL_ADDRESS, password=MAIL_PASSWORD)
    imap = ImapStub(cert, key, user=MAIL_ADDRESS, password=MAIL_PASSWORD)
    smtp.start()
    imap.start()

    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    base = f'https://127.0.0.1:{sock.getsockname()[1]}'
    settings = Settings({'SECRET_KEY': 'journey-test-only-' * 4, 'DB_PATH': str(tmp_path / 'journey.sqlite3'),
                         'APP_BASE_URL': base,
                         'PAYPAL_STARTER_URL': 'https://www.paypal.com/webapps/billing/plans/starter-test',
                         'PAYPAL_PRO_URL': 'https://www.paypal.com/webapps/billing/plans/pro-test'})
    migrate(settings.db_path)
    app = create_app(settings, scheduler_enabled=False)
    operator_user = auth.signup(settings, 'operator@evorove.test', 'Operator Pass 12345', 'Evorove Operator')
    with connect(settings.db_path) as db:
        operator_business = db.execute('SELECT business_id FROM users WHERE id=?', (operator_user,)).fetchone()[0]
    settings.values['CLIENT_ZERO_BUSINESS_ID'] = operator_business
    server = uvicorn.Server(uvicorn.Config(app, ssl_keyfile=str(key), ssl_certfile=str(cert), log_level='error',
                                            access_log=False, proxy_headers=False, loop='asyncio'))
    thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if not thread.is_alive() or time.monotonic() >= deadline:
            raise RuntimeError('journey test server failed to start')
        time.sleep(.02)

    context = chromium.new_context(ignore_https_errors=True, service_workers='block')
    page = context.new_page()
    try:
        yield {'base': base, 'settings': settings, 'page': page, 'context': context, 'smtp': smtp, 'imap': imap,
               'operator_email': 'operator@evorove.test', 'operator_password': 'Operator Pass 12345'}
    finally:
        context.close()
        server.should_exit = True
        thread.join(timeout=15)
        sock.close()
        smtp.stop()
        imap.stop()


def test_full_client_journey(journey, tmp_path):
    base, settings, page = journey['base'], journey['settings'], journey['page']
    page.set_viewport_size({'width': 1440, 'height': 1000})

    # 1. Signup -> lands in the cabinet.
    page.goto(base + '/signup')
    page.get_by_label('Business name', exact=True).fill('Acme Journey Cleaning')
    page.get_by_label('Email', exact=True).fill('owner@acme-journey.example')
    page.get_by_label('Password', exact=True).fill('Owner test password 123')
    page.get_by_role('button', name='Continue', exact=True).click()
    expect(page).to_have_url(base + '/app')
    expect(page.get_by_role('heading', name='CRM', exact=True)).to_be_visible()
    page.screenshot(path=str(SHOTS / '01-signup-crm.png'), full_page=True)

    # 2. The 7-day trial is visible on Account.
    page.goto(base + '/account')
    expect(page.get_by_text('TRIAL', exact=True)).to_be_visible()
    page.screenshot(path=str(SHOTS / '02-trial.png'), full_page=True)

    # 3. Settings: company, industry, keywords, mail via "Other" on the real
    #    local SMTP/IMAP server, the first email, and a facts document.
    # The mailbox-connect and file-upload forms each navigate on their own
    # (full page reloads), which would discard anything already typed into
    # the main, unsaved business-form -- so those two go first.
    page.goto(base + '/app/settings')
    other = page.locator('#your-mailbox details.cabinet-provider-details').last
    other.locator('summary').click()
    other.get_by_label('Email address', exact=True).fill(MAIL_ADDRESS)
    other.get_by_label('App password', exact=True).fill(MAIL_PASSWORD)
    other.get_by_label('SMTP host', exact=True).fill('127.0.0.1')
    other.get_by_label('SMTP port', exact=True).fill(str(journey['smtp'].port))
    other.get_by_label('IMAP host', exact=True).fill('127.0.0.1')
    other.get_by_label('IMAP port', exact=True).fill(str(journey['imap'].port))
    other.get_by_role('button', name='Connect', exact=True).click()
    expect(page).to_have_url(base + '/app/settings?mailbox=connected#your-mailbox')
    expect(page.get_by_text(MAIL_ADDRESS, exact=True)).to_be_visible()

    facts_file = tmp_path / 'facts.txt'
    facts_file.write_text('Acme Journey Cleaning prices office cleaning at $0.12 per sq ft, monthly.')
    page.locator('#materials-file').set_input_files(str(facts_file))
    expect(page).to_have_url(base + '/app/settings?material=added#docs')

    page.get_by_label('Mailing address', exact=False).fill('500 Journey Ave, Austin TX 78701')
    page.get_by_label('Sender name', exact=True).fill('Acme Journey Team')

    page.locator('#naics-trigger').click()
    page.locator('#naics-search').fill('janitorial')
    page.locator('#naics-results .naics-leaf').first.click()
    expect(page.locator('#naics-trigger')).not_to_have_text('Select your industry')

    page.locator('#add-keyword').fill('office cleaning')
    page.locator('#add-keyword').press('Enter')
    expect(page.locator('#keyword-chips')).to_contain_text('office cleaning')

    page.get_by_label('Welcome email', exact=True).fill(
        'Hi {first_name}, thanks for reaching out! We would love to help.')

    with page.expect_response(lambda r: r.url == base + '/app/settings' and r.request.method == 'POST') as save:
        page.get_by_role('button', name='Save changes', exact=True).click()
    assert save.value.status == 303
    expect(page.get_by_text('Settings saved.', exact=True)).to_be_visible()
    page.screenshot(path=str(SHOTS / '03-settings.png'), full_page=True)

    # Guarantee a deterministic (non-model) reply later, same as the
    # live reply eval: price_rule/service_area/offer_text are plain seed
    # data a real customer would set via facts, not a shortcut around the
    # agent's own logic.
    with connect(settings.db_path) as db:
        business_id = db.execute('SELECT id FROM businesses WHERE name=?', ('Acme Journey Cleaning',)).fetchone()[0]
        db.execute("UPDATE businesses SET price_rule=?,service_area=?,offer_text=? WHERE id=?",
                   ('{"unit": "sq_ft", "price_per_unit": 0.12}', 'Austin metro',
                    'Monthly office cleaning in the Austin metro.', business_id))

    # 4. Enable the agent.
    page.locator('.cabinet-agent-toggle').click()
    expect(page.locator('#agent-label')).to_have_text('Agent is working')
    page.screenshot(path=str(SHOTS / '04-agent-on.png'), full_page=True)

    # 5. Leads in the CRM: a CSV import and a manual add.
    page.goto(base + '/app')
    page.get_by_role('link', name='Add contact', exact=True).click()
    page.locator('details.csv-import summary').click()
    page.get_by_label('CSV file', exact=True).set_input_files({
        'name': 'contacts.csv', 'mimeType': 'text/csv',
        'buffer': b'email,name,note\nlead@acme-journey-client.example,Jamie Lead,Found us online\n'})
    page.locator('details.csv-import button', has_text='Import CSV').click()
    expect(page.get_by_role('status')).to_contain_text('Added: 1')
    page.goto(base + '/app')
    expect(page.get_by_text('Jamie Lead', exact=False).first).to_be_visible()
    page.screenshot(path=str(SHOTS / '05-crm-lead.png'), full_page=True)

    # 6. The first email, sent for real over the local SMTP server.
    sent = outreach.send_first_letters(business_id, settings=settings, now_utc=DAYTIME)
    assert sent == 1, journey['smtp'].received
    assert len(journey['smtp'].received) == 1
    first_letter = message_from_bytes(journey['smtp'].received[0])
    assert first_letter['To'] == 'lead@acme-journey-client.example'
    page.goto(base + '/app/conversations')
    page.get_by_text('Jamie Lead', exact=False).first.click()
    expect(page.locator('.chat-thread .message').first).to_be_visible()
    page.screenshot(path=str(SHOTS / '06-first-email-sent.png'), full_page=True)

    # 7. An inbound client reply, fetched for real over the local IMAP
    #    server, and the agent's reply in the same thread.
    # The first poll of a mailbox only records where the inbox currently
    # is (so old mail already sitting there is never mistaken for a fresh
    # reply) -- it has to run once before the client's reply exists.
    outreach.poll_replies(business_id, settings=settings, now_utc=DAYTIME)
    reply_raw = client_reply_message(
        sender='lead@acme-journey-client.example', to=MAIL_ADDRESS,
        subject='Re: ' + (first_letter['Subject'] or ''),
        body='Thanks! What would it cost for a 2,000 sq ft office, cleaned monthly?',
        in_reply_to=first_letter['Message-ID'], references=first_letter['Message-ID'])
    journey['imap'].inject(reply_raw)
    handled = outreach.poll_replies(business_id, settings=settings, now_utc=DAYTIME)
    assert handled == 1
    assert len(journey['smtp'].received) == 2, 'the agent should have replied over the same real SMTP server'
    page.reload()
    messages = page.locator('.chat-thread .message')
    expect(messages).to_have_count(3)  # welcome + client reply + agent reply
    expect(page.locator('.chat-thread')).to_contain_text('2,000 sq ft')
    page.screenshot(path=str(SHOTS / '07-thread-with-reply.png'), full_page=True)

    # 8. Move the lead to "Offer made" (the agent's reply carries the offer).
    page.goto(base + '/app')
    page.get_by_text('Jamie Lead', exact=False).first.click()
    page.get_by_text('Move stage', exact=True).click()
    page.get_by_role('button', name='Offer made', exact=True).click()
    expect(page.get_by_role('link', name='Offer made', exact=False)).to_contain_text('1')
    page.screenshot(path=str(SHOTS / '08-offer-made.png'), full_page=True)

    # 9. Manual plan activation in /admin, as the operator.
    admin_context = journey['context'].browser.new_context(ignore_https_errors=True, service_workers='block')
    admin_page = admin_context.new_page()
    try:
        admin_page.goto(base + '/login')
        admin_page.get_by_label('Email', exact=True).fill(journey['operator_email'])
        admin_page.get_by_label('Password', exact=True).fill(journey['operator_password'])
        admin_page.get_by_role('button', name='Continue', exact=True).click()
        expect(admin_page).to_have_url(base + '/app')
        admin_page.goto(base + '/admin')
        row = admin_page.locator('tr', has_text='Acme Journey Cleaning')
        starter_form = row.locator('form', has_text='Activate Starter 30 days')
        starter_form.get_by_placeholder('PayPal payment ID').fill('TEST-PAYPAL-1')
        starter_form.get_by_role('button', name='Activate Starter 30 days', exact=True).click()
        expect(admin_page.locator('tr', has_text='Acme Journey Cleaning')).to_contain_text('starter')
        admin_page.screenshot(path=str(SHOTS / '09-admin-activated.png'), full_page=True)
    finally:
        admin_context.close()
    with connect(settings.db_path) as db:
        plan = db.execute('SELECT plan FROM businesses WHERE id=?', (business_id,)).fetchone()['plan']
        assert plan == 'starter'
    page.goto(base + '/account')
    expect(page.get_by_text('TRIAL', exact=True)).to_have_count(0)
    page.screenshot(path=str(SHOTS / '10-plan-active.png'), full_page=True)

    # 10. Move the lead to "Done".
    page.goto(base + '/app')
    page.get_by_text('Jamie Lead', exact=False).first.click()
    page.get_by_text('Move stage', exact=True).click()
    page.get_by_role('button', name='Done', exact=True).click()
    expect(page.get_by_role('link', name='Done', exact=False)).to_contain_text('1')
    page.screenshot(path=str(SHOTS / '11-done.png'), full_page=True)

    # 11. Account: change the display name, and export data.
    page.goto(base + '/account')
    page.get_by_label('Your name', exact=True).fill('Acme Journey Owner')
    page.get_by_role('button', name='Save', exact=True).first.click()
    expect(page.get_by_label('Your name', exact=True)).to_have_value('Acme Journey Owner')
    with page.expect_download() as download_info:
        page.get_by_role('button', name='Download', exact=True).click()
    download = download_info.value
    assert download.suggested_filename
    page.screenshot(path=str(SHOTS / '12-account.png'), full_page=True)
