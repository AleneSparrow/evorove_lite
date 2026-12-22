import hashlib
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app import auth, billing
from app.db import ROOT, connect, migrate, now
from app.main import create_app
from app.settings import Settings


@pytest.fixture
def settings(tmp_path):
    return Settings({'SECRET_KEY': 'test-only-' * 6, 'DB_PATH': str(tmp_path / 'test.sqlite3'),
                     'APP_BASE_URL': 'https://testserver',
                     'PAYPAL_STARTER_URL': 'https://www.paypal.com/webapps/billing/plans/starter-test',
                     'PAYPAL_PRO_URL': 'https://www.paypal.com/webapps/billing/plans/pro-test'})


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings, scheduler_enabled=False), base_url='https://testserver', follow_redirects=False) as client:
        yield client


def form(client, page, target=None, **fields):
    response = client.get(page)
    token = re.search('name="csrf" value="([^"]+)"', response.text)[1]
    return client.post(target or page, data={'csrf': token, **fields})


def signup(client, email='owner@example.com'):
    return form(client, '/signup', email=email, password='long password 123', business_name='Acme')


def business(settings):
    with connect(settings.db_path) as db:
        return dict(db.execute('SELECT * FROM businesses').fetchone())


def enable_ai(settings, business_id=None, key='sk-ant-test-xxxx'):
    from app.keys import store
    bid = business_id or business(settings)['id']
    store(settings, bid, key)
    return bid


def test_migrations_and_health(client, settings):
    assert client.get('/health').json() == {
        'status': 'ok',
        'scheduler': {kind: {'last_success_at': None}
                      for kind in ('search', 'send', 'poll', 'follow_up')},
        'stale': True,
    }
    migrate(settings.db_path)
    with connect(settings.db_path) as db:
        assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        applied = {name for (name,) in db.execute('SELECT name FROM schema_migrations')}
        files = {file.name for file in (ROOT / 'migrations').glob('*.sql')}
        assert applied == files
        assert '008_auth_identities.sql' in applied
        assert '009_trial.sql' in applied
        assert '010_client_metrics.sql' in applied
        assert '011_embed_widget.sql' in applied
        assert '012_meeting_slot.sql' in applied
        assert '013_gmail_connect.sql' in applied
        assert '014_provider_keys.sql' in applied
        assert '015_google_calendar.sql' in applied
        assert '016_calendar_book_links.sql' in applied
        assert '017_widget_chat_link.sql' in applied
        assert '018_person_contacts.sql' in applied


def test_health_reports_last_success_and_search_freshness(client, settings):
    fresh = datetime.now(timezone.utc) - timedelta(hours=25)
    old = fresh - timedelta(days=2)
    with connect(settings.db_path) as db:
        db.execute("INSERT INTO runs(id,kind,started_at,finished_at,status) VALUES ('search-old','search',?,?,'ok')",
                   (old.isoformat(), old.isoformat()))
        db.execute("INSERT INTO runs(id,kind,started_at,finished_at,status) VALUES ('search-failed','search',?,?,'failed')",
                   (now(), now()))
        db.execute("INSERT INTO runs(id,kind,started_at,finished_at,status) VALUES ('search-fresh','search',?,?,'ok')",
                   (fresh.isoformat(), fresh.isoformat()))
        db.execute("INSERT INTO runs(id,kind,started_at,finished_at,status) VALUES ('poll-ok','poll',?,?,'ok')",
                   (old.isoformat(), old.isoformat()))
    health = client.get('/health').json()
    assert health['status'] == 'ok'
    assert health['stale'] is False
    assert health['scheduler']['search']['last_success_at'] == fresh.isoformat()
    assert health['scheduler']['poll']['last_success_at'] == old.isoformat()
    assert health['scheduler']['send']['last_success_at'] is None

    stale = datetime.now(timezone.utc) - timedelta(hours=27)
    with connect(settings.db_path) as db:
        db.execute("UPDATE runs SET finished_at=? WHERE id='search-fresh'", (stale.isoformat(),))
    assert client.get('/health').json()['stale'] is True


def test_signup_login_logout(client, settings):
    assert signup(client).status_code == 303
    assert client.get('/app').status_code == 200
    with connect(settings.db_path) as db:
        user = db.execute('SELECT * FROM users').fetchone()
        assert user['role'] == 'owner'
        assert user['password_hash'].startswith('$argon2id$')
        assert db.execute('SELECT count(*) FROM sessions').fetchone()[0] == 1
    response = form(client, '/app', '/logout')
    assert response.status_code == 303
    assert client.get('/app').status_code == 303
    response = form(client, '/login', email='OWNER@example.com', password='long password 123')
    assert response.status_code == 303
    assert 'Secure' in response.headers['set-cookie']
    assert 'HttpOnly' in response.headers['set-cookie']
    assert 'SameSite=lax' in response.headers['set-cookie']


def test_legacy_pbkdf2_login_upgrades_hash(client, settings):
    signup(client)
    password = 'long password 123'
    salt = bytes.fromhex('00112233445566778899aabbccddeeff')
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, 390_000).hex()
    legacy = f'pbkdf2_sha256$390000${salt.hex()}${digest}'
    with connect(settings.db_path) as db:
        db.execute("UPDATE users SET password_hash=? WHERE email='owner@example.com'", (legacy,))

    assert form(client, '/app', '/logout').status_code == 303
    assert form(client, '/login', email='owner@example.com', password=password).status_code == 303
    with connect(settings.db_path) as db:
        upgraded = db.execute("SELECT password_hash FROM users WHERE email='owner@example.com'").fetchone()[0]
    assert upgraded.startswith('$argon2id$')
    assert upgraded != legacy


def test_legacy_pbkdf2_rejects_wrong_password_without_rehash(client, settings):
    signup(client)
    salt = bytes.fromhex('00112233445566778899aabbccddeeff')
    digest = hashlib.pbkdf2_hmac('sha256', b'long password 123', salt, 390_000).hex()
    legacy = f'pbkdf2_sha256$390000${salt.hex()}${digest}'
    with connect(settings.db_path) as db:
        db.execute("UPDATE users SET password_hash=? WHERE email='owner@example.com'", (legacy,))

    assert form(client, '/app', '/logout').status_code == 303
    assert form(client, '/login', email='owner@example.com', password='wrong password 456').status_code == 401
    with connect(settings.db_path) as db:
        assert db.execute("SELECT password_hash FROM users WHERE email='owner@example.com'").fetchone()[0] == legacy


def test_password_validation_csrf_and_duplicates(client, settings):
    assert form(client, '/signup', email='a@example.com', password='short', business_name='A').status_code == 400
    assert client.post('/signup', data={'email': 'x@example.com'}).status_code == 403
    assert signup(client).status_code == 303
    assert signup(client).status_code == 400
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM businesses').fetchone()[0] == 1
    assert form(client, '/login', email='owner@example.com', password='incorrect').status_code == 401


def test_rate_limits_persist(client, settings):
    for _ in range(8):
        assert form(client, '/forgot-password', email='absent@example.com').status_code == 200
    assert form(client, '/forgot-password', email='absent@example.com').status_code == 429


def test_password_reset_end_to_end(client, settings, monkeypatch):
    sent = []
    monkeypatch.setattr(auth, 'send_reset', lambda s, email, token: sent.append((email, token)))
    signup(client)
    assert form(client, '/forgot-password', email='owner@example.com').status_code == 200
    token = sent[0][1]
    with connect(settings.db_path) as db:
        assert db.execute('SELECT token_hash FROM password_resets').fetchone()[0] != token
    assert form(client, '/reset?token=' + token, '/reset', token=token, password='new password 456').status_code == 303
    assert client.get('/app').status_code == 303
    assert form(client, '/reset?token=' + token, '/reset', token=token, password='new password 789').status_code == 400
    assert form(client, '/login', email='owner@example.com', password='long password 123').status_code == 401
    assert form(client, '/login', email='owner@example.com', password='new password 456').status_code == 303


def test_signup_opens_trial_and_old_billing_routes_are_gone(client, settings):
    signup(client)
    row = business(settings)
    assert row['plan'] == 'trial' and billing.entitled(row)
    assert client.post('/billing/webhook', content=b'{}').status_code == 404
    assert client.post('/api/v1/billing/webhook', content=b'{}').status_code == 404
    assert form(client, '/app', '/billing/checkout/starter').status_code == 404


def test_login_rate_limit_counts_only_failed_attempts(client, settings):
    signup(client)
    for _ in range(10):
        assert form(client, '/login', email='owner@example.com', password='long password 123').status_code == 303
        assert form(client, '/app', '/logout').status_code == 303
    for _ in range(9):
        assert form(client, '/login', email='owner@example.com', password='wrong password 456').status_code == 401
    assert form(client, '/login', email='owner@example.com', password='wrong password 456').status_code == 429
    assert form(client, '/login', email='owner@example.com', password='long password 123').status_code == 429


def test_payment_link_for_scopes_checkout_to_person():
    url = billing.payment_link_for(
        {'id': 'business-1', 'payment_link': 'https://store.example/checkout/buy?discount=SAVE'},
        'person-1',
    )
    query = parse_qs(urlparse(url).query)
    assert query == {
        'discount': ['SAVE'],
        'checkout[custom][business_id]': ['business-1'],
        'checkout[custom][person_id]': ['person-1'],
    }


def test_client_zero_is_always_entitled_without_a_subscription():
    # Evorove selling its own subscription (client 0) never needs a paid plan.
    row = {'id': 'biz-zero', 'plan': None, 'paid_until': None, 'trial_ends_at': None, 'subscription_status': 'incomplete'}
    assert not billing.entitled(row)
    assert billing.entitled(row, client_zero_id='biz-zero')
    assert not billing.entitled(row, client_zero_id='some-other-business')
    assert not billing.entitled(row, client_zero_id='')


def test_staff_cannot_access_owner_pages(client, settings):
    signup(client)
    with connect(settings.db_path) as db:
        db.execute("UPDATE users SET role='staff'")
    assert client.get('/app').status_code == 403
    assert client.get('/admin').status_code == 403


def test_expired_session_and_reset(client, settings):
    signup(client)
    with connect(settings.db_path) as db:
        user = db.execute('SELECT id FROM users').fetchone()[0]
        db.execute("UPDATE sessions SET expires_at='2000-01-01T00:00:00+00:00'")
        db.execute('INSERT INTO password_resets VALUES (?,?,?,0)', (auth.digest('expired'), user, '2000-01-01T00:00:00+00:00'))
    assert client.get('/app').status_code == 303
    assert form(client, '/reset', token='expired', password='another password').status_code == 400


def test_smtp_uses_verified_starttls(settings, monkeypatch):
    captured = []
    settings.values.update({'SYSTEM_SMTP_HOST': 'smtp.example.com', 'SYSTEM_SMTP_FROM': 'support@example.com',
                            'SYSTEM_SMTP_USER': 'system', 'SYSTEM_SMTP_PASSWORD': 'test-password'})
    class SMTP:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ('smtp.example.com', 587, 15)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def starttls(self, context):
            import ssl
            assert context.verify_mode == ssl.CERT_REQUIRED
            captured.append('tls')
        def login(self, user, password):
            assert captured == ['tls']
            captured.append('login')
        def send_message(self, message):
            assert captured == ['tls', 'login']
            assert 'https://testserver/reset?token=test-token' in message.get_content()
            captured.append('sent')
    monkeypatch.setattr(auth.smtplib, 'SMTP', SMTP)
    auth.send_reset(settings, 'owner@example.com', 'test-token')
    assert captured[-1] == 'sent'


def test_local_defaults_generate_persistent_secret(tmp_path, monkeypatch):
    from app.settings import load
    monkeypatch.chdir(tmp_path)
    for key in ('SECRET_KEY', 'APP_BASE_URL', 'DB_PATH'):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / '.env').write_text('SECRET_KEY=\nAPP_BASE_URL=\nDB_PATH=\n')
    first = load()
    assert len(first.secret) >= 32
    assert first.secret == load().secret
    assert first.base_url == 'https://localhost:8000'
    assert first.db_path == 'evorove.sqlite3'
    assert (tmp_path / '.local/dev-secret').stat().st_mode & 0o777 == 0o600
    monkeypatch.setenv('APP_BASE_URL', 'https://evorove.example')
    with pytest.raises(ValueError, match='SECRET_KEY'):
        load()


def test_local_mailbox_password_reset(tmp_path, monkeypatch, settings):
    from email import message_from_string
    monkeypatch.chdir(tmp_path)
    settings.values['APP_BASE_URL'] = 'https://localhost:8000'
    migrate(settings.db_path)
    user = auth.signup(settings, 'dev@example.com', 'original password', 'Dev')
    auth.request_reset(settings, 'dev@example.com', '127.0.0.1')
    files = list((tmp_path / '.local/mailbox').glob('*.eml'))
    assert len(files) == 1
    assert files[0].stat().st_mode & 0o777 == 0o600
    message = message_from_string(files[0].read_text())
    body = message.get_payload(decode=True).decode()
    link = re.search(r'https://localhost:8000/reset\?token=\S+', body)[0]
    token = parse_qs(urlparse(link).query)['token'][0]
    auth.reset_password(settings, token, 'replacement password')
    assert auth.login(settings, 'dev@example.com', 'replacement password', '127.0.0.1') == user


def test_env_example_has_only_empty_values():
    from app.db import ROOT
    entries = (ROOT / '.env.example').read_text().splitlines()
    assert {'MARKET_SIGNALS=', 'PER_RUN_TOKEN_BUDGET=', 'EXTRA_ALLOWED_ORIGINS=',
            'OPERATOR_NAME=', 'OPERATOR_ADDRESS=', 'TRIAL_MAX_SENDS=',
            'TRIAL_MAX_SEARCH_RUNS=', 'GOOGLE_CLIENT_ID=', 'GOOGLE_CLIENT_SECRET=',
            'MS_CLIENT_ID=', 'MS_CLIENT_SECRET=', 'MODEL_PRICES_PATH=',
            'PAYPAL_STARTER_URL=', 'PAYPAL_PRO_URL='} <= set(entries)
    assert len(entries) == 29  # PayPal's swap for Lemon Squeezy, plus PARSER_SHARED_KEY
    assert all(line.endswith('=') and line.count('=') == 1 for line in entries)
