"""Provider keys: encryption, status tracking, usage, and the all-platform-key routing."""
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest

from app import keys, llm, scheduler
from app.db import connect, migrate, now
from app.main import create_app
from test_core import business, client, settings, signup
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
    assert keys.available(s, 'biz-a')  # the platform key, not this row, now gates availability
    keys.remove(s, 'biz-a')
    assert keys.public_view(s, 'biz-a') is None


def test_ask_always_uses_the_platform_key_for_every_business(db, monkeypatch):
    """2026-12 redesign: bring-your-own-key is gone. A stored per-business key
    (left over from before, or written directly against the table) is never read."""
    s = settings_from_env()
    add_business(db, 'biz-a')
    add_business(db, 'biz-b')
    keys.store(s, 'biz-a', SECRET_A)
    keys.store(s, 'biz-b', SECRET_B)
    assert keys.uses_platform(s, 'biz-a') and keys.uses_platform(s, 'biz-b')
    seen, _ = recording_client(monkeypatch)
    assert llm.ask('system', 'user', purpose='offer_reading', business_id='biz-a') == {'ok': True}
    assert llm.ask('system', 'user', purpose='offer_reading', business_id='biz-b') == {'ok': True}
    assert seen == [PLATFORM, PLATFORM]
    assert keys.resolve(s, 'biz-a') == PLATFORM


def test_a_bad_platform_key_alerts_the_operator_and_never_updates_a_business_row(db, monkeypatch):
    """With one shared key, a failure is a platform incident, not a per-business
    one: no provider_keys row is touched, every business stays `available`, and
    the alert goes to the operator (client zero), never to the affected
    customer -- there is no key field left in their Settings to fix it with."""
    import anthropic
    s = settings_from_env()
    add_business(db, 'client-zero')
    add_business(db, 'biz-a')
    add_business(db, 'biz-b')
    keys.store(s, 'biz-a', SECRET_A)
    with connect(db) as database:
        database.execute("UPDATE businesses SET plan='pro',subscription_status='active',outreach_paused=0")
    mailed = []
    monkeypatch.setattr('app.notify.owner_email', lambda *args: mailed.append(args) or True)
    denied = Messages(fail=(1, status_error(anthropic.AuthenticationError, 401)))
    recording_client(monkeypatch, denied)
    with pytest.raises(keys.ProviderKeyError):
        llm.ask('system', 'user', purpose='offer_reading', business_id='biz-a')
    assert keys.public_view(s, 'biz-a')['status'] == 'valid'  # untouched: no per-business tracking any more
    assert keys.available(s, 'biz-a') and keys.available(s, 'biz-b')
    assert mailed and mailed[0][1] == 'client-zero'
    dispatched = tick_dispatches(monkeypatch, s)
    assert ('biz-a', 'search') in dispatched and ('biz-b', 'search') in dispatched


def test_low_credits_is_classified_and_raises_credits_low(db, monkeypatch):
    import anthropic
    s = settings_from_env()
    add_business(db, 'client-zero')
    add_business(db, 'biz-a')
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
    assert keys.available(s, 'biz-a')
    assert mailed and mailed[0][1] == 'client-zero'


def test_a_bad_platform_key_on_client_zero_itself_does_not_email_anyone(db, monkeypatch):
    """client-zero is both the affected business and the operator here --
    there is nobody else to alert, so this must not try to email itself."""
    import anthropic
    s = settings_from_env()
    add_business(db, 'client-zero')
    mailed = []
    monkeypatch.setattr('app.notify.owner_email', lambda *args: mailed.append(args) or True)
    denied = Messages(fail=(1, status_error(anthropic.AuthenticationError, 401)))
    recording_client(monkeypatch, denied)
    with pytest.raises(keys.ProviderKeyError):
        llm.ask('system', 'user', purpose='offer_reading', business_id='client-zero')
    assert mailed == []
    with connect(db) as database:
        assert database.execute(
            "SELECT 1 FROM log WHERE business_id='client-zero' AND event='ai_key_mail'").fetchone()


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
    assert '9999999' not in page.text
