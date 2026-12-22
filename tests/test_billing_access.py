"""Regression coverage for paid-through cancellation and unsafe owner notes."""
import csv
import io
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import billing, scheduler
from app.db import connect, migrate
from test_core import client, settings, signup, business, form
from test_pricing import activate, upload


@pytest.mark.parametrize('plan', ['starter', 'pro'])
@pytest.mark.parametrize('ends,allowed', [
    ('future', True),
    ('2026-11-03T13:00:00Z', False),
    ('2020-01-01T00:00:00Z', False),
    (None, False), ('invalid', False), ('2099-01-01T00:00:00', False),
])
def test_cancelled_access_across_webhook_import_search_and_scheduler(client, settings, monkeypatch, plan, ends, allowed):
    signup(client)
    activate(settings, plan)
    if ends == 'future':
        ends = (datetime.now(timezone.utc) + timedelta(days=3)).astimezone(
            timezone(timedelta(hours=7))).isoformat()
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET paid_until=?, subscription_status='incomplete', outreach_paused=0", (ends,))
    row = business(settings)
    moment = datetime(2026, 11, 3, 13, tzinfo=timezone.utc)
    # Access is evaluated at "now" for HTTP routes; pin paid_until relative to wall clock for those.
    live_allowed = bool(ends and billing.utc_date(ends) and datetime.now(timezone.utc) < billing.utc_date(ends))
    assert billing.entitled(row, moment) == allowed
    assert billing.can_search(row, moment) == (allowed and plan == 'pro')
    assert billing.can_search(row) == (allowed and plan == 'pro')
    assert row['subscription_ends_at'] == (billing.utc_date(ends).isoformat() if billing.utc_date(ends) else None)
    response = form(client, '/app/base', '/app/base/manual', email='buyer@example.com', note='Manual follow up takes too long')
    assert response.status_code == (200 if live_allowed else 403)
    jobs = scheduler.Scheduler(settings)
    calls = []
    monkeypatch.setattr(jobs, 'dispatch', lambda bid, kind, since=None: calls.append(kind))
    client.portal.call(jobs.tick, moment)
    assert calls == ((['search'] if plan == 'pro' else []) + ['send', 'poll', 'follow_up'] if allowed else [])
    if live_allowed:
        assert client.get('/app/search-preview/status').status_code == (200 if plan == 'pro' else 403)


def test_scheduler_runs_send_and_search_for_client_zero_without_a_subscription(client, settings, monkeypatch):
    # Client 0 (Evorove selling its own subscription) never needs a paid plan
    # of its own, but it must still run.
    signup(client)
    zero = business(settings)['id']
    settings.values['CLIENT_ZERO_BUSINESS_ID'] = zero
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET outreach_paused=0,brief='x' WHERE id=?", (zero,))
    moment = datetime(2026, 11, 3, 13, tzinfo=timezone.utc)
    jobs = scheduler.Scheduler(settings)
    calls = []
    monkeypatch.setattr(jobs, 'dispatch', lambda bid, kind, since=None: calls.append((bid, kind)))
    client.portal.call(jobs.tick, moment)
    assert calls == [(zero, 'search'), (zero, 'send'), (zero, 'poll'), (zero, 'follow_up')]


def test_scheduler_does_not_run_for_an_ordinary_business_without_a_subscription(client, settings, monkeypatch):
    signup(client)
    bid = business(settings)['id']
    settings.values['CLIENT_ZERO_BUSINESS_ID'] = 'some-other-business'
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET outreach_paused=0,brief='x',trial_ends_at=? WHERE id=?",
                   ((datetime.now(timezone.utc) - timedelta(days=1)).isoformat(), bid))
    moment = datetime(2026, 11, 3, 13, tzinfo=timezone.utc)
    jobs = scheduler.Scheduler(settings)
    calls = []
    monkeypatch.setattr(jobs, 'dispatch', lambda bid, kind, since=None: calls.append((bid, kind)))
    client.portal.call(jobs.tick, moment)
    assert calls == []


def test_paid_until_expires_and_extend_restores_access(client, settings):
    signup(client)
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET plan='starter', paid_until='2026-11-04T00:00:00+00:00'")
    row = business(settings)
    assert billing.entitled(row, datetime(2026, 11, 3, tzinfo=timezone.utc))
    assert not billing.entitled(row, datetime(2026, 11, 4, tzinfo=timezone.utc))
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET paid_until='2099-01-01T00:00:00+00:00'")
    assert billing.entitled(business(settings))


@pytest.mark.parametrize('status', ['paused', 'past_due', 'unpaid', 'expired'])
def test_other_statuses_do_not_grant_access(client, settings, status):
    signup(client)
    row = business(settings) | {'plan': 'starter', 'paid_until': None, 'trial_ends_at': None,
                                'subscription_status': status, 'subscription_ends_at': '2099-01-01T00:00:00Z'}
    assert not billing.entitled(row)


@pytest.mark.parametrize('mode', ['manual', 'csv'])
@pytest.mark.parametrize('note', ['Visit https://example.com', 'See www.example.com',
    'Email owner@example.com', 'Call +1 212 555 1234', 'Save 20% today',
    'Pay $100 today', 'Offer a discount today', 'We guarantee better sales'])
def test_unsafe_notes_are_skipped_without_inserting(client, settings, mode, note):
    signup(client)
    activate(settings)
    if mode == 'manual':
        response = form(client, '/app/base', '/app/base/manual', email='buyer@example.com', note=note)
    else:
        stream = io.StringIO()
        csv.writer(stream).writerows([['email', 'note'], ['buyer@example.com', note],
                                    ['safe@example.com', 'Manual follow up takes too long']])
        response = upload(client, stream.getvalue())
    assert response.status_code == 200
    assert 'Skipped: 1' in response.text
    assert 'Note contains a link, price or discount — remove it' in response.text
    assert f'Added: {int(mode == "csv")}' in response.text
    with connect(settings.db_path) as db:
        assert db.execute("SELECT count(*) FROM people WHERE email='buyer@example.com'").fetchone()[0] == 0


def test_migration_preserves_existing_business_and_is_repeatable(client, settings):
    signup(client)
    row = business(settings)
    migrate(settings.db_path)
    assert business(settings) == row
    assert 'subscription_ends_at' in row and row['subscription_ends_at'] is None


def test_playwright_version_is_pinned():
    assert 'playwright==1.63.0' in Path('requirements-dev.txt').read_text().splitlines()
