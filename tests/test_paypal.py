"""PayPal payment links, 7-day trial, owner activation, pause, reminder."""
from datetime import datetime, timedelta, timezone

from app import billing, notify, scheduler
from app.db import connect
from test_core import business, client, form, settings, signup
from test_pricing import activate


STARTER = 'https://www.paypal.com/webapps/billing/plans/starter-test'
PRO = 'https://www.paypal.com/webapps/billing/plans/pro-test'
HELP = 'Secure card payment via PayPal. No PayPal account needed. Your plan is activated within a few hours after payment.'


def enable_paypal(settings):
    settings.values['PAYPAL_STARTER_URL'] = STARTER
    settings.values['PAYPAL_PRO_URL'] = PRO


def expire_trial(settings):
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET trial_ends_at=?, outreach_paused=0", (past,))


def as_operator(settings):
    settings.values['CLIENT_ZERO_BUSINESS_ID'] = business(settings)['id']


def test_env_example_lists_empty_paypal_urls():
    from app.db import ROOT
    text = (ROOT / '.env.example').read_text()
    assert 'PAYPAL_STARTER_URL=\n' in text and 'PAYPAL_PRO_URL=\n' in text
    assert 'LEMONSQUEEZY' not in text


def test_signup_starts_a_seven_day_trial(client, settings):
    assert billing.TRIAL_DAYS == 7
    signup(client)
    row = business(settings)
    assert row['plan'] == 'trial'
    ends = billing.utc_date(row['trial_ends_at'])
    created = billing.utc_date(row['created_at'])
    assert ends and created and abs((ends - created) - timedelta(days=7)) < timedelta(seconds=2)
    assert billing.entitled(row)
    html = client.get('/app').text
    assert 'Trial:' in html and 'days left' in html
    assert 'Subscribe to keep the agent running' not in html


def test_pricing_and_cabinet_use_paypal_links(client, settings):
    enable_paypal(settings)
    landing = client.get('/').text
    assert f'href="{STARTER}"' in landing and f'href="{PRO}"' in landing
    assert 'Subscribe — $199/mo' in landing and 'Subscribe — $499/mo' in landing
    assert 'target="_blank"' in landing
    assert HELP in landing
    signup(client)
    cabinet = client.get('/app/billing').text
    assert 'Subscribe — $199/mo' in cabinet and STARTER in cabinet
    assert HELP in cabinet
    assert 'Lemon Squeezy' not in landing + cabinet


def test_empty_paypal_url_hides_button_and_shows_contact(client, settings):
    settings.values['PAYPAL_STARTER_URL'] = ''
    settings.values['PAYPAL_PRO_URL'] = ''
    html = client.get('/').text
    assert 'Subscribe — $199/mo' not in html
    assert 'Contact us to subscribe' in html
    assert 'mailto:support@evorove.com' in html


def test_expired_trial_pauses_agent_keeps_data_and_shows_banner(client, settings, monkeypatch):
    enable_paypal(settings)
    signup(client)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        db.execute("INSERT INTO people(id,business_id,email,pain,evidence_quote,source_url,stage,created_at,updated_at) "
                   "VALUES ('p1',?,'keep@example.com','pain','quote','owner','cold',datetime('now'),datetime('now'))",
                   (bid,))
    expire_trial(settings)
    jobs = scheduler.Scheduler(settings)
    calls = []
    monkeypatch.setattr(jobs, 'dispatch', lambda *a, **k: calls.append(a))
    client.portal.call(jobs.tick, datetime.now(timezone.utc))
    row = business(settings)
    assert not billing.entitled(row)
    assert row['outreach_paused'] == 1
    html = client.get('/app').text
    assert 'Subscribe to keep the agent running' in html
    assert 'Subscribe — $199/mo' in html
    assert HELP in html
    with connect(settings.db_path) as db:
        assert db.execute("SELECT email FROM people WHERE id='p1'").fetchone()[0] == 'keep@example.com'
    assert calls == []


def test_admin_is_owner_only_and_logs_activation(client, settings):
    signup(client)
    assert client.get('/admin').status_code == 403
    as_operator(settings)
    page = client.get('/admin')
    assert page.status_code == 200
    assert 'Activate Starter 30 days' in page.text
    bid = business(settings)['id']
    assert form(client, '/admin', f'/admin/{bid}/activate/starter', payment_note='PAYPAL-1').status_code == 303
    row = business(settings)
    assert row['plan'] == 'starter' and row['payment_note'] == 'PAYPAL-1'
    assert billing.entitled(row) and billing.paid_through(row)
    with connect(settings.db_path) as db:
        log = db.execute("SELECT event, detail FROM log WHERE event='admin_activate_starter'").fetchone()
    assert log and 'PAYPAL-1' in log['detail']
    assert form(client, '/admin', f'/admin/{bid}/activate/pro', payment_note='PAYPAL-2').status_code == 303
    assert business(settings)['plan'] == 'pro'
    before = billing.utc_date(business(settings)['paid_until'])
    assert form(client, '/admin', f'/admin/{bid}/extend', payment_note='PAYPAL-3').status_code == 303
    after = billing.utc_date(business(settings)['paid_until'])
    assert after - before >= timedelta(days=29)


def test_admin_rejects_a_regular_client(client, settings):
    signup(client)
    as_operator(settings)
    form(client, '/app', '/logout')
    signup(client, 'client@example.com')
    assert client.get('/admin').status_code == 403


def test_payment_reminder_is_sent_once_three_days_before_paid_until(client, settings, monkeypatch):
    enable_paypal(settings)
    signup(client)
    activate(settings, 'starter')
    paid = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=10)
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET paid_until=?', (paid.isoformat(),))
    sent = []
    monkeypatch.setattr(notify, 'system_email', lambda s, to, subject, body: sent.append((to, subject, body)) or True)
    jobs = scheduler.Scheduler(settings)
    client.portal.call(jobs.tick, paid - timedelta(days=4))
    assert sent == []
    window = paid - timedelta(days=2)
    client.portal.call(jobs.tick, window)
    client.portal.call(jobs.tick, window + timedelta(hours=1))
    assert len(sent) == 1
    assert sent[0][0] == 'owner@example.com'
    assert STARTER in sent[0][2]


def test_templates_and_code_have_no_lemon_squeezy():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    banned = ('lemon squeezy', 'lemonsqueezy', 'lemonsqueezy.com')
    for folder in (root / 'app',):
        for path in folder.rglob('*'):
            if path.suffix.lower() not in {'.py', '.html', '.css', '.js'}:
                continue
            text = path.read_text().lower()
            for phrase in banned:
                assert phrase not in text, path
