"""3-day Lemon Squeezy trial: access, limits, one trial per person, ending notice."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from app import billing, notify, outreach, scheduler
from app.db import connect, migrate, now
from test_core import business, client, deliver, enable_ai, event, form, settings, signup
from test_guards import DAYTIME, add_out_messages, make_business, make_person


def trial_event(bid, *, status='on_trial', plan='starter', stamp='2026-11-03T10:00:00Z',
                ends=None, customer_id=7, sub='sub-trial',
                email='owner@example.com', name='subscription_created'):
    if ends is None:
        ends = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    payload = event(bid, stamp=stamp, status=status)
    payload['meta']['event_name'] = name
    payload['meta']['event_id'] = str(uuid4())
    payload['data']['id'] = sub
    payload['data']['attributes'].update(
        variant_id=200 if plan == 'pro' else 100, customer_id=customer_id,
        trial_ends_at=ends, user_email=email, ends_at=None)
    return payload


def test_webhook_on_trial_grants_plan_access_and_is_idempotent(client, settings):
    signup(client)
    bid = business(settings)['id']
    payload = trial_event(bid, plan='pro')
    assert deliver(client, settings, payload).status_code == 200
    assert deliver(client, settings, payload).status_code == 200
    row = business(settings)
    assert row['subscription_status'] == 'on_trial'
    assert row['plan'] == 'pro'
    assert row['trial_ends_at'] == payload['data']['attributes']['trial_ends_at']
    assert billing.entitled(row)
    assert billing.can_search(row)
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET brief='US founders with visible pain' WHERE id=?", (bid,))
    html = client.get('/app').text
    assert 'Trial:' in html and 'days left' in html
    assert '>Find people</button>' in html
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM billing_events').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM trial_claims').fetchone()[0] >= 1


def test_trial_end_becomes_active_or_lapses(client, settings):
    signup(client)
    bid = business(settings)['id']
    payload = trial_event(bid)
    assert deliver(client, settings, payload).status_code == 200
    paid = trial_event(bid, status='active', stamp='2026-11-06T10:00:01Z', name='subscription_updated',
                       ends=payload['data']['attributes']['trial_ends_at'])
    assert deliver(client, settings, paid).status_code == 200
    row = business(settings)
    assert row['subscription_status'] == 'active' and billing.entitled(row)
    assert row['trial_ends_at'] == payload['data']['attributes']['trial_ends_at']

    form(client, '/app', '/logout')
    signup(client, 'lapsed@example.com')
    with connect(settings.db_path) as db:
        other_id = db.execute("SELECT business_id FROM users WHERE email='lapsed@example.com'").fetchone()[0]
    assert deliver(client, settings, trial_event(other_id, customer_id=99, email='lapsed@example.com',
                                                 sub='sub-lapse')).status_code == 200
    expired = trial_event(other_id, status='expired', stamp='2026-11-06T10:00:02Z', customer_id=99,
                          email='lapsed@example.com', sub='sub-lapse', name='subscription_expired')
    assert deliver(client, settings, expired).status_code == 200
    with connect(settings.db_path) as db:
        lapsed = dict(db.execute('SELECT * FROM businesses WHERE id=?', (other_id,)).fetchone())
    assert lapsed['subscription_status'] == 'expired'
    assert not billing.entitled(lapsed)
    past = lapsed | {'subscription_status': 'on_trial', 'trial_ends_at': '2026-11-03T09:00:00+00:00'}
    assert not billing.entitled(past, datetime(2026, 11, 3, 10, tzinfo=timezone.utc))


def test_cancel_during_trial_closes_access(client, settings):
    signup(client)
    bid = business(settings)['id']
    assert deliver(client, settings, trial_event(bid)).status_code == 200
    cancelled = trial_event(bid, status='cancelled', stamp='2026-11-03T12:00:00Z',
                            name='subscription_cancelled')
    cancelled['data']['attributes']['ends_at'] = '2026-11-03T12:00:00Z'
    assert deliver(client, settings, cancelled).status_code == 200
    row = business(settings)
    assert row['subscription_status'] == 'cancelled'
    assert not billing.entitled(row, datetime(2026, 11, 3, 13, tzinfo=timezone.utc))
    assert 'Start your subscription' in client.get('/app').text


def test_trial_send_and_search_limits(client, settings, monkeypatch):
    settings.values['TRIAL_MAX_SENDS'] = '2'
    settings.values['TRIAL_MAX_SEARCH_RUNS'] = '1'
    signup(client)
    bid = business(settings)['id']
    payload = trial_event(bid, plan='pro')
    assert deliver(client, settings, payload).status_code == 200
    starts = payload['data']['attributes']['trial_ends_at'][:10]
    with connect(settings.db_path) as db:
        for n in range(2):
            pid = str(uuid4())
            db.execute("INSERT INTO people(id,business_id,email,pain,evidence_quote,source_url,stage,created_at,updated_at) "
                       "VALUES (?,?,?,?,?,'owner','cold',?,?)",
                       (pid, bid, f'p{n}@example.com', 'pain text here', 'pain text here', now(), now()))
            db.execute("INSERT INTO messages(id,person_id,direction,subject,body,move,created_at) "
                       "VALUES (?,?, 'out','s','b','greet',?)", (str(uuid4()), pid, now()))
    html = client.get('/app').text
    assert f'Trial limit reached. Your plan starts on {starts}.' in html
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET brief='US founders with visible pain' WHERE id=?", (bid,))
    enable_ai(settings, bid)
    jobs = scheduler.Scheduler(settings)
    first = jobs.claim(bid, 'search')
    monkeypatch.setattr(scheduler.search, 'run_search', lambda *a, **kw: [])
    jobs.execute(first, bid, 'search')
    with connect(settings.db_path) as db:
        assert db.execute('SELECT status FROM runs WHERE id=?', (first,)).fetchone()[0] == 'ok'
    second = jobs.claim(bid, 'search')
    monkeypatch.setattr(scheduler.search, 'run_search', lambda *a, **kw: pytest.fail('second search'))
    jobs.execute(second, bid, 'search')
    with connect(settings.db_path) as db:
        assert db.execute('SELECT status FROM runs WHERE id=?', (second,)).fetchone()[0] == 'skipped'
    html = client.get('/app').text
    assert f'Trial limit reached. Your plan starts on {starts}.' in html
    assert '>Find people</button>' not in html
    assert form(client, '/app', '/app/find-people').status_code == 403


def test_repeat_trial_is_blocked_by_email_and_customer_id(client, settings, monkeypatch):
    signup(client)
    bid = business(settings)['id']
    assert deliver(client, settings, trial_event(bid)).status_code == 200
    expired = trial_event(bid, status='expired', stamp='2026-11-07T10:00:00Z', name='subscription_expired')
    assert deliver(client, settings, expired).status_code == 200
    payloads = []
    monkeypatch.setattr(billing.httpx, 'post', lambda url, **kw: payloads.append(kw['json']) or httpx.Response(
        201, json={'data': {'attributes': {'url': 'https://store.lemonsqueezy.com/checkout/new'}}},
        request=httpx.Request('POST', url)))
    assert form(client, '/app', '/billing/checkout/starter').status_code == 303
    assert payloads[0]['data']['attributes']['checkout_options']['skip_trial'] is True

    form(client, '/app', '/logout')
    signup(client, 'other@example.com')
    with connect(settings.db_path) as db:
        other = db.execute("SELECT business_id FROM users WHERE email='other@example.com'").fetchone()[0]
    repeat = trial_event(other, customer_id=7, email='other@example.com', sub='sub-repeat')
    assert deliver(client, settings, repeat).status_code == 200
    with connect(settings.db_path) as db:
        row = dict(db.execute('SELECT * FROM businesses WHERE id=?', (other,)).fetchone())
        ignored = db.execute("SELECT count(*) FROM log WHERE business_id=? AND event='trial_repeat_ignored'",
                             (other,)).fetchone()[0]
    assert row['subscription_status'] == 'incomplete'
    assert row['ls_subscription_id'] == 'sub-repeat'
    assert ignored == 1
    assert not billing.entitled(row)


def test_trial_ending_email_is_sent_once_in_the_24h_window(client, settings, monkeypatch):
    signup(client)
    bid = business(settings)['id']
    ends = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=3)
    assert deliver(client, settings, trial_event(bid, ends=ends.strftime('%Y-%m-%dT%H:%M:%SZ'))).status_code == 200
    sent = []
    monkeypatch.setattr(notify, 'system_email', lambda s, to, subject, body: sent.append((to, subject, body)) or True)
    jobs = scheduler.Scheduler(settings)
    too_early = ends - timedelta(hours=25)
    client.portal.call(jobs.tick, too_early)
    assert sent == []
    window = ends - timedelta(hours=12)
    client.portal.call(jobs.tick, window)
    client.portal.call(jobs.tick, window + timedelta(minutes=15))
    assert len(sent) == 1
    assert sent[0][0] == 'owner@example.com'
    assert sent[0][1] == 'Your trial ends tomorrow'
    assert 'Your trial ends tomorrow' in sent[0][2]
    assert '/app/billing' in sent[0][2]


def test_trial_cap_stops_first_letter_run(settings):
    settings.values['TRIAL_MAX_SENDS'] = '1'
    migrate(settings.db_path)
    make_business(settings, subscription_status='on_trial', outreach_paused=0)
    first = make_person(settings, email='one@clinic.example')
    make_person(settings, email='two@clinic.example')
    add_out_messages(settings, first['id'], 1, stamp=DAYTIME.isoformat())
    assert outreach.send_first_letters('biz-1', settings=settings, send=lambda *a, **k: True,
                                       now_utc=DAYTIME) == 0
    with connect(settings.db_path) as db:
        assert ('trial_cap',) in {tuple(row) for row in db.execute(
            "SELECT detail FROM log WHERE event='send_blocked'")}
