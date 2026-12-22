"""7-day signup trial: access, limits, ending notice."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app import billing, notify, outreach, scheduler
from app.db import connect, migrate, now
from test_core import business, client, enable_ai, form, settings, signup
from test_guards import DAYTIME, add_out_messages, make_business, make_person


def test_signup_grants_trial_access_and_search(client, settings):
    signup(client)
    row = business(settings)
    assert row['plan'] == 'trial'
    assert billing.entitled(row)
    assert billing.can_search(row)
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET brief='US founders with visible pain' WHERE id=?", (row['id'],))
    html = client.get('/app').text
    assert 'Trial:' in html and 'days left' in html
    assert '>Find people</button>' in html


def test_trial_end_lapses_without_payment(client, settings):
    signup(client)
    row = business(settings)
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET trial_ends_at=?', (past,))
    row = business(settings)
    assert not billing.entitled(row)
    html = client.get('/app').text
    assert 'Subscribe to keep the agent running' in html


def test_trial_send_and_search_limits(client, settings, monkeypatch):
    settings.values['TRIAL_MAX_SENDS'] = '2'
    settings.values['TRIAL_MAX_SEARCH_RUNS'] = '1'
    signup(client)
    bid = business(settings)['id']
    starts = business(settings)['trial_ends_at'][:10]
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


def test_trial_ending_email_is_sent_once_in_the_24h_window(client, settings, monkeypatch):
    signup(client)
    bid = business(settings)['id']
    ends = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=12)
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET trial_ends_at=? WHERE id=?', (ends.isoformat(), bid))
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
    make_business(settings, plan='trial', subscription_status='on_trial', outreach_paused=0,
                  trial_ends_at=(datetime.now(timezone.utc) + timedelta(days=7)).isoformat())
    first = make_person(settings, email='one@clinic.example')
    make_person(settings, email='two@clinic.example')
    add_out_messages(settings, first['id'], 1, stamp=DAYTIME.isoformat())
    assert outreach.send_first_letters('biz-1', settings=settings, send=lambda *a, **k: True,
                                       now_utc=DAYTIME) == 0
    with connect(settings.db_path) as db:
        assert ('trial_cap',) in {tuple(row) for row in db.execute(
            "SELECT detail FROM log WHERE event='send_blocked'")}
