"""Bring-your-own Anthropic key: save, isolate, pause, usage, and never leak the secret."""
import logging
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest

from app import keys, llm, scheduler
from app.db import connect, migrate, now
from app.main import create_app
from test_core import business, client, enable_ai, form, settings, signup
from test_llm import Messages, status_error


SECRET_A = 'sk-ant-SECRET-aaaa'
SECRET_B = 'sk-ant-SECRET-bbbb'
PLATFORM = 'sk-ant-PLATFORM-envk'


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / 'keys.sqlite3'
    monkeypatch.setenv('DB_PATH', str(path))
    monkeypatch.setenv('SECRET_KEY', 'test-only-' * 6)
    monkeypatch.setenv('ANTHROPIC_API_KEY', PLATFORM)
    monkeypatch.setenv('ANTHROPIC_MODEL', 'claude-sonnet-4-5')
    monkeypatch.setenv('CLIENT_ZERO_BUSINESS_ID', 'client-zero')
    monkeypatch.setenv('DAILY_TOKEN_BUDGET', '400000')
    monkeypatch.setenv('PER_RUN_TOKEN_BUDGET', '150000')
    migrate(path)
    return path


def settings_from_env():
    from app.settings import load
    return load()


def add_business(path, bid):
    with connect(path) as database:
        database.execute('INSERT INTO businesses (id,name,created_at) VALUES (?,?,?)', (bid, bid, now()))
        database.execute('INSERT INTO users (id,email,password_hash,business_id,role,created_at) VALUES (?,?,?,?,?,?)',
                         (str(uuid4()), bid + '@example.com', 'x', bid, 'owner', now()))
    return bid


def tick_dispatches(monkeypatch, settings):
    jobs = scheduler.Scheduler(settings)
    dispatched = []
    monkeypatch.setattr(jobs, 'dispatch', lambda bid, kind, since=None: dispatched.append((bid, kind)))
    import asyncio
    asyncio.run(jobs.tick(datetime(2026, 11, 3, 13, 0, tzinfo=timezone.utc)))
    return dispatched


def recording_client(monkeypatch, messages=None):
    seen = []
    inbox = messages or Messages()

    class FakeAnthropic:
        def __init__(self, api_key, max_retries=0, timeout=60):
            seen.append(api_key)
            self.messages = inbox
            self.models = type('Models', (), {'list': staticmethod(lambda: [])})()

    monkeypatch.setattr('anthropic.Anthropic', FakeAnthropic)
    monkeypatch.setattr(llm, '_sleep', lambda seconds: None)
    return seen, inbox


def test_store_encrypts_and_keeps_last4(db):
    s = settings_from_env()
    add_business(db, 'biz-a')
    view = keys.store(s, 'biz-a', SECRET_A)
    assert view['last4'] == 'aaaa' and view['status'] == 'valid'
    with connect(db) as database:
        row = dict(database.execute('SELECT * FROM provider_keys WHERE business_id=?', ('biz-a',)).fetchone())
    assert row['key_encrypted'] != SECRET_A
    assert SECRET_A not in row['key_encrypted']
    assert keys.decrypt_key(s, row['key_encrypted']) == SECRET_A
    assert keys.public_view(s, 'biz-a')['last4'] == 'aaaa'


def test_save_checks_and_remove(db, monkeypatch):
    s = settings_from_env()
    add_business(db, 'biz-a')
    monkeypatch.setattr(keys, 'verify_anthropic', lambda key: keys.VALID if key == SECRET_A else keys.INVALID)
    assert keys.save(s, 'biz-a', SECRET_A)['status'] == 'valid'
    assert keys.save(s, 'biz-a', SECRET_B)['status'] == 'invalid'
    assert not keys.available(s, 'biz-a')
    keys.remove(s, 'biz-a')
    assert keys.public_view(s, 'biz-a') is None


def test_ask_uses_each_business_key_and_never_the_platform_key(db, monkeypatch):
    s = settings_from_env()
    add_business(db, 'biz-a')
    add_business(db, 'biz-b')
    keys.store(s, 'biz-a', SECRET_A)
    keys.store(s, 'biz-b', SECRET_B)
    seen, _ = recording_client(monkeypatch)
    assert llm.ask('system', 'user', purpose='offer_reading', business_id='biz-a') == {'ok': True}
    assert llm.ask('system', 'user', purpose='offer_reading', business_id='biz-b') == {'ok': True}
    assert seen == [SECRET_A, SECRET_B]


def test_client_zero_uses_env_key_even_if_a_row_exists(db, monkeypatch):
    s = settings_from_env()
    add_business(db, 'client-zero')
    keys.store(s, 'client-zero', SECRET_A)
    seen, _ = recording_client(monkeypatch)
    llm.ask('system', 'user', purpose='offer_reading', business_id='client-zero')
    assert seen == [PLATFORM]
    assert keys.resolve(s, 'client-zero') == PLATFORM


def test_401_pauses_and_emails_without_taking_down_the_scheduler(db, monkeypatch):
    import anthropic
    s = settings_from_env()
    add_business(db, 'biz-a')
    add_business(db, 'biz-b')
    keys.store(s, 'biz-a', SECRET_A)
    keys.store(s, 'biz-b', SECRET_B)
    with connect(db) as database:
        database.execute("UPDATE businesses SET plan='pro',subscription_status='active',outreach_paused=0")
    mailed = []
    monkeypatch.setattr('app.notify.owner_email', lambda *args: mailed.append(args) or True)
    denied = Messages(fail=(1, status_error(anthropic.AuthenticationError, 401)))
    recording_client(monkeypatch, denied)
    with pytest.raises(keys.ProviderKeyError):
        llm.ask('system', 'user', purpose='offer_reading', business_id='biz-a')
    assert keys.public_view(s, 'biz-a')['status'] == 'invalid'
    assert not keys.available(s, 'biz-a')
    assert keys.available(s, 'biz-b')
    assert mailed and mailed[0][1] == 'biz-a'
    dispatched = tick_dispatches(monkeypatch, s)
    assert ('biz-b', 'search') in dispatched
    assert all(bid != 'biz-a' for bid, kind in dispatched)


def test_low_credits_pauses_and_emails_without_taking_down_the_scheduler(db, monkeypatch):
    import anthropic
    s = settings_from_env()
    add_business(db, 'biz-a')
    add_business(db, 'biz-b')
    keys.store(s, 'biz-a', SECRET_A)
    keys.store(s, 'biz-b', SECRET_B)
    with connect(db) as database:
        database.execute("UPDATE businesses SET plan='pro',subscription_status='active',outreach_paused=0")
    mailed = []
    monkeypatch.setattr('app.notify.owner_email', lambda *args: mailed.append(args) or True)
    request = httpx.Request('POST', 'https://api.anthropic.com/v1/messages')
    err = anthropic.BadRequestError(
        'Your credit balance is too low to access the Anthropic API',
        response=httpx.Response(400, request=request),
        body={'error': {'message': 'Your credit balance is too low to access the Anthropic API'}})
    denied = Messages(fail=(1, err))
    recording_client(monkeypatch, denied)
    with pytest.raises(keys.ProviderKeyError, match='credits_low'):
        llm.ask('system', 'user', purpose='offer_reading', business_id='biz-a')
    assert keys.public_view(s, 'biz-a')['status'] == 'credits_low'
    assert not keys.available(s, 'biz-a')
    assert keys.available(s, 'biz-b')
    assert mailed and mailed[0][1] == 'biz-a'
    dispatched = tick_dispatches(monkeypatch, s)
    assert ('biz-b', 'search') in dispatched
    assert all(bid != 'biz-a' for bid, kind in dispatched)


def test_usage_is_counted_per_business(db, monkeypatch):
    s = settings_from_env()
    add_business(db, 'biz-a')
    add_business(db, 'biz-b')
    keys.store(s, 'biz-a', SECRET_A)
    keys.store(s, 'biz-b', SECRET_B)
    recording_client(monkeypatch)
    llm.ask('system', 'user', purpose='offer_reading', business_id='biz-a')
    usage = keys.month_usage(s, 'biz-a', datetime(2026, 11, 25, tzinfo=timezone.utc))
    other = keys.month_usage(s, 'biz-b', datetime(2026, 11, 25, tzinfo=timezone.utc))
    assert usage['tokens'] == 14 and usage['tokens_in'] == 10 and usage['tokens_out'] == 4
    assert other['tokens'] == 0
    assert usage['usd_text'] == f'{keys.estimate_usd(s, 10, 4):.2f}'


def test_key_never_appears_in_logs_html_or_api(client, settings, monkeypatch, caplog):
    signup(client)
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(keys, 'verify_anthropic', lambda key: keys.VALID)
    page = form(client, '/app/settings', '/app/settings/ai-key', anthropic_api_key=SECRET_A)
    assert page.status_code == 303
    shown = client.get('/app/settings')
    assert shown.status_code == 200
    assert SECRET_A not in shown.text
    assert 'key_encrypted' not in shown.text
    assert '••••aaaa' in shown.text
    assert 'Valid' in shown.text
    assert SECRET_A not in caplog.text
    assert SECRET_A not in client.get('/health').text
    assert SECRET_A not in client.get('/app').text
    with connect(settings.db_path) as db:
        blob = db.execute('SELECT key_encrypted FROM provider_keys').fetchone()[0]
    assert blob != SECRET_A and SECRET_A not in blob


def test_settings_empty_valid_and_invalid_states(client, settings, monkeypatch):
    signup(client)
    empty = client.get('/app/settings')
    assert 'AI key' in empty.text
    assert 'Anthropic API key' in empty.text
    assert 'console.anthropic.com' in empty.text
    assert '/app/anthropic/billing' in empty.text
    assert '/app/anthropic/keys' in empty.text
    assert 'Claude.ai' in empty.text
    assert 'Add your Anthropic API key in Settings to start' in client.get('/app').text
    monkeypatch.setattr(keys, 'verify_anthropic', lambda key: keys.INVALID)
    form(client, '/app/settings', '/app/settings/ai-key', anthropic_api_key=SECRET_B)
    bad = client.get('/app/settings?key=invalid')
    assert 'Invalid' in bad.text and '••••bbbb' in bad.text
    assert SECRET_B not in bad.text
    monkeypatch.setattr(keys, 'verify_anthropic', lambda key: keys.VALID)
    form(client, '/app/settings?replace=1', '/app/settings/ai-key', anthropic_api_key=SECRET_A)
    good = client.get('/app/settings')
    assert 'Valid' in good.text and '••••aaaa' in good.text
    assert SECRET_A not in good.text
    form(client, '/app/settings', '/app/settings/ai-key', action='remove')
    gone = client.get('/app/settings')
    assert 'name="anthropic_api_key"' in gone.text
    assert '••••aaaa' not in gone.text


def test_board_banner_pauses_trial_without_a_key(client, settings):
    from app import guards
    signup(client)
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET subscription_status='on_trial',plan='pro',brief='US founders',outreach_paused=0")
    bid = business(settings)['id']
    page = client.get('/app')
    assert 'Add your Anthropic API key in Settings to start' in page.text
    ok, reason = guards.can_send(bid, 'lead@example.com', datetime.now(timezone.utc), settings=settings)
    assert ok is False and reason == 'ai_key_required'
    enable_ai(settings)
    assert 'Add your Anthropic API key in Settings to start' not in client.get('/app').text


def test_metrics_card_shows_this_month_usage(client, settings):
    signup(client)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        db.execute('INSERT INTO runs (id,business_id,kind,started_at,status,tokens_in,tokens_out) VALUES (?,?,?,?,?,?,?)',
                   ('u1', bid, 'search', now(), 'ok', 1_000_000, 1_000_000))
        db.execute('INSERT INTO runs (id,business_id,kind,started_at,status,tokens_in,tokens_out) VALUES (?,?,?,?,?,?,?)',
                   ('u2', 'other', 'search', now(), 'ok', 9_999_999, 0))
    settings.values['ANTHROPIC_MODEL'] = 'claude-sonnet-4-5'
    page = client.get('/app/metrics')
    shown = 'AI usage this month: 2000000 tokens, ~$18.00'
    assert shown in page.text
    assert shown in client.get('/app/settings').text
    assert '9999999' not in page.text
