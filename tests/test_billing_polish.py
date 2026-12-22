"""Billing UI, execution authorization, local scheduling and dependency regressions."""
from datetime import datetime, timedelta, timezone
from importlib.metadata import version
from pathlib import Path

import pytest
from selectolax.lexbor import LexborHTMLParser

from app import billing, scheduler
from app.db import connect
from test_core import business, client, settings, signup
from test_pricing import activate


@pytest.mark.parametrize('plan,paid,trial,access', [
    ('starter', 'future', None, True),
    ('starter', 'past', None, False),
    ('trial', None, 'future', True),
    ('trial', None, 'past', False),
])
def test_board_subscription_actions(client, settings, plan, paid, trial, access):
    signup(client)
    paid_until = None
    trial_ends = None
    if paid == 'future':
        paid_until = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    elif paid == 'past':
        paid_until = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    if trial == 'future':
        trial_ends = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    elif trial == 'past':
        trial_ends = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET plan=?, paid_until=?, trial_ends_at=?', (plan, paid_until, trial_ends))
    html = client.get('/app').text
    assert ('Subscribe to keep the agent running' in html) == (not access)
    assert ('Subscribe — $199/mo' in html) == (not access)


@pytest.mark.parametrize('plan,paid', [('starter', 'future'), ('pro', 'past')])
def test_execute_search_checks_access_itself(client, settings, monkeypatch, plan, paid):
    signup(client)
    stamp = ((datetime.now(timezone.utc) + timedelta(days=3)) if paid == 'future'
             else (datetime.now(timezone.utc) - timedelta(days=1))).isoformat()
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET plan=?, paid_until=?', (plan, stamp))
    bid = business(settings)['id']
    jobs = scheduler.Scheduler(settings)
    run = jobs.claim(bid, 'search')
    monkeypatch.setattr(scheduler.search, 'run_search', lambda *a, **kw: pytest.fail('Search must be blocked'))
    jobs.execute(run, bid, 'search')
    with connect(settings.db_path) as db:
        assert db.execute('SELECT status FROM runs WHERE id=?', (run,)).fetchone()[0] == 'skipped'
        row = db.execute("SELECT detail FROM log WHERE event='search_skipped' AND business_id=?", (bid,)).fetchone()
        assert 'Pro with subscription access' in row[0]


@pytest.mark.parametrize('stamp,status,blocked', [
    ('2026-11-03T16:59:59+00:00', 'ok', False),
    ('2026-11-03T17:00:00+00:00', 'ok', True),
    ('2026-11-04T00:01:00+00:00', 'failed', False),
    ('2026-11-04T17:00:00+00:00', 'ok', False),
])
def test_scheduled_search_only_success_in_owner_day(client, settings, monkeypatch, stamp, status, blocked):
    signup(client)
    activate(settings, 'pro')
    bid = business(settings)['id']
    jobs = scheduler.Scheduler(settings)
    with connect(settings.db_path) as db:
        db.execute('INSERT INTO runs(id,business_id,kind,started_at,status) VALUES (?,?,?,?,?)',
                   ('old', bid, 'search', stamp, status))
    scheduled = []
    def dispatch(bid, kind, since=None):
        if kind == 'search':
            assert since == '2026-11-03T17:00:00+00:00'
            scheduled.append(jobs.claim(bid, kind, since))
    monkeypatch.setattr(jobs, 'dispatch', dispatch)
    client.portal.call(jobs.tick, datetime(2026, 11, 4, 13, tzinfo=timezone.utc))
    assert (scheduled[0] is None) == blocked


def test_readme_access_contract():
    text = Path('README.md').read_text()
    assert 'billing.entitled' in text and 'paid_until' in text and 'trial_ends_at' in text


def test_direct_dependencies_pinned_and_lexbor_works():
    for line in Path('requirements.txt').read_text().splitlines():
        name, pinned = line.split('==')
        assert version(name) == pinned
    assert LexborHTMLParser('<p>Lexbor works</p>').css_first('p').text() == 'Lexbor works'


def test_expired_board_shows_paypal_subscribe_links(client, settings):
    signup(client)
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET plan='trial', trial_ends_at=?",
                   ((datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),))
    html = client.get('/app').text
    assert 'Subscribe — $199/mo' in html
    assert 'target="_blank"' in html
    assert billing.PAYMENT_HELP in html
