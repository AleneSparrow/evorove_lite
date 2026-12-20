from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.board import dashboard, format_meeting_start, parse_period
from app.db import connect, now
from app.main import create_app
from test_app import add_person as add_live_person
from test_core import business, client, settings, signup

CURRENT = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)


def at(*parts):
    return datetime(*parts, tzinfo=timezone.utc).isoformat()


def add_person(db, bid, person_id, created, *, source='owner', stage='cold'):
    db.execute(
        'INSERT INTO people (id,business_id,name,email,pain,evidence_quote,source_url,stage,created_at,updated_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?)',
        (person_id, bid, person_id, person_id + '@example.com', 'A real pain', 'A real quote',
         source, stage, created, created))


def add_message(db, person_id, message_id, direction, created, move=None):
    db.execute('INSERT INTO messages (id,person_id,direction,body,move,created_at) VALUES (?,?,?,?,?,?)',
               (message_id, person_id, direction, 'Hello', move, created))


def seed(settings, current=CURRENT):
    # Keep all activity at fixed offsets from the report clock.
    def ago(days=0, *, hours=0):
        return (current - timedelta(days=days, hours=hours)).isoformat()

    with connect(settings.db_path) as db:
        own = db.execute('SELECT id FROM businesses ORDER BY created_at').fetchone()[0]
        other = 'other-biz'
        db.execute('INSERT INTO businesses (id,name,created_at) VALUES (?,?,?)', (other, 'Other Co', now()))
        add_person(db, own, 'own-cold', ago(0, hours=5), source='owner', stage='cold')
        add_person(db, own, 'own-progress', ago(5, hours=5), source='owner', stage='in_progress')
        add_person(db, own, 'search-offer', ago(20, hours=5), source='https://found.example', stage='offer_made')
        add_person(db, own, 'search-paid', ago(46, hours=5), source='https://found.example', stage='done')
        add_person(db, own, 'old', ago(147, hours=5), source='owner', stage='cold')
        add_person(db, other, 'foreign', ago(0, hours=5), source='owner', stage='done')
        add_message(db, 'own-progress', 'm-own-greet', 'out', ago(5, hours=3), 'greet')
        add_message(db, 'own-progress', 'm-own-reply', 'in', ago(4, hours=3))
        add_message(db, 'search-offer', 'm-search-greet', 'out', ago(19, hours=3), 'greet')
        add_message(db, 'search-offer', 'm-search-reply', 'in', ago(18, hours=3))
        add_message(db, 'search-offer', 'm-search-offer', 'out', ago(17, hours=3), 'OFFER')
        add_message(db, 'search-paid', 'm-paid-greet', 'out', ago(45, hours=3), 'greet')
        add_message(db, 'search-paid', 'm-paid-offer', 'out', ago(36, hours=3), 'offer')
        add_message(db, 'foreign', 'm-foreign-greet', 'out', ago(0, hours=3), 'greet')
        add_message(db, 'foreign', 'm-foreign-reply', 'in', ago(0, hours=2))
        add_message(db, 'foreign', 'm-foreign-offer', 'out', ago(0, hours=1), 'offer')
        db.execute('INSERT INTO payments (id,business_id,person_id,source,test_mode,amount_cents,created_at) VALUES (?,?,?,?,?,?,?)',
                   ('pay-live', own, 'search-paid', 'manual', 0, 15000, ago(35, hours=3)))
        db.execute('INSERT INTO payments (id,business_id,person_id,source,test_mode,amount_cents,created_at) VALUES (?,?,?,?,?,?,?)',
                   ('pay-test', own, 'search-paid', 'manual', 1, 99000, ago(0, hours=3)))
        db.execute('INSERT INTO payments (id,business_id,person_id,source,test_mode,amount_cents,created_at) VALUES (?,?,?,?,?,?,?)',
                   ('pay-sub', own, None, 'lemonsqueezy', 0, 4900, ago(0, hours=3)))
        db.execute('INSERT INTO payments (id,business_id,person_id,source,test_mode,amount_cents,created_at) VALUES (?,?,?,?,?,?,?)',
                   ('pay-foreign', other, 'foreign', 'manual', 0, 99999, ago(0, hours=3)))
        db.execute('INSERT INTO meetings (id,business_id,person_id,created_at) VALUES (?,?,?,?)',
                   ('meet-foreign', other, 'foreign', ago(0, hours=3)))
    return own


def report(settings, period='30'):
    return dashboard(settings, seed(settings), period, CURRENT)


def funnel(data):
    return {step['title']: step for step in data['funnel']}


def source(data, key):
    return next(item for item in data['sources'] if item['key'] == key)


def test_parse_period_defaults_to_thirty():
    assert parse_period(None) == '30'
    assert parse_period('999') == '30'
    assert [parse_period(key) for key in ('7', '30', '90', 'all')] == ['7', '30', '90', 'all']


def test_each_metric_on_fixtures(settings):
    signup_business(settings)
    data = report(settings, '30')
    assert data['people_added'] == 3
    assert data['emails_sent'] == 3
    assert data['replies'] == 2
    assert data['reply_rate'] == '66.7'
    assert data['in_progress'] == 1
    assert data['offers_sent'] == 1
    assert data['payments_count'] == 0
    assert data['payments_cents'] == 0
    assert data['payments_amount'] == '$0.00'
    assert data['meetings_booked'] == 0
    assert data['empty'] is False
    steps = funnel(data)
    assert [steps[name]['count'] for name in ('Leads', 'In progress', 'Offer made', 'Done')] == [1, 1, 1, 0]
    assert steps['Leads']['rate'] is None
    assert steps['In progress']['rate'] == '100.0'
    assert steps['Offer made']['rate'] == '100.0'
    assert steps['Done']['rate'] == '0.0'


def test_payments_count_and_amount_from_recorded_events(settings):
    signup_business(settings)
    data = report(settings, '90')
    assert data['people_added'] == 4
    assert data['emails_sent'] == 5
    assert data['replies'] == 2
    assert data['offers_sent'] == 2
    assert data['payments_count'] == 1
    assert data['payments_cents'] == 15000
    assert data['payments_amount'] == '$150.00'
    assert funnel(data)['Done']['count'] == 1


def test_periods_and_all_time(settings):
    signup_business(settings)
    bid = seed(settings)
    week, month, quarter, forever = (dashboard(settings, bid, period, CURRENT) for period in ('7', '30', '90', 'all'))
    assert week['people_added'] == 2
    assert week['emails_sent'] == 1
    assert week['replies'] == 1
    assert week['offers_sent'] == 0
    assert week['payments_count'] == 0
    assert month['people_added'] == 3
    assert quarter['people_added'] == 4
    assert forever['people_added'] == 5
    assert forever['emails_sent'] == 5
    assert forever['payments_count'] == 1
    assert [step['count'] for step in forever['funnel']] == [2, 1, 1, 1]


def test_sources_split_own_contacts_and_search(settings):
    signup_business(settings)
    bid = seed(settings)
    data = dashboard(settings, bid, '30', CURRENT)
    own, found = source(data, 'own'), source(data, 'search')
    assert own['label'] == 'Your contacts'
    assert found['label'] == 'Found by search'
    assert (own['people_added'], own['emails_sent'], own['replies'], own['offers_sent'], own['payments_count']) == (2, 1, 1, 0, 0)
    assert (found['people_added'], found['emails_sent'], found['replies'], found['offers_sent'], found['payments_count']) == (1, 2, 1, 1, 0)
    data = dashboard(settings, bid, 'all', CURRENT)
    found = source(data, 'search')
    assert found['payments_count'] == 1
    assert found['payments_amount'] == '$150.00'


def test_other_business_is_invisible(settings):
    signup_business(settings)
    data = report(settings, 'all')
    assert data['people_added'] == 5
    assert data['payments_cents'] == 15000
    assert data['meetings_booked'] == 0
    assert '$999.99' not in data['payments_amount']
    assert data['emails_sent'] == 5
    assert data['replies'] == 2


def test_empty_state(settings):
    signup_business(settings)
    bid = business(settings)['id']
    data = dashboard(settings, bid, '30', CURRENT)
    assert data['empty'] is True
    assert data['people_added'] == 0
    assert data['emails_sent'] == 0
    assert data['replies'] == 0
    assert data['payments_count'] == 0


def test_dashboard_rejects_naive_datetime(settings):
    signup_business(settings)
    try:
        dashboard(settings, business(settings)['id'], '30', datetime(2026, 11, 25, 15, 0))
    except ValueError as exc:
        assert 'timezone-aware' in str(exc)
    else:
        raise AssertionError('expected ValueError')


def signup_business(settings):
    with TestClient(create_app(settings, scheduler_enabled=False), base_url='https://testserver', follow_redirects=False) as browser:
        signup(browser)


def test_dashboard_page_empty_state_and_results_link(client, settings):
    signup(client)
    page = client.get('/dashboard')
    assert page.status_code == 200
    assert 'No activity yet. Add contacts to get started.' in page.text
    assert 'People added' not in page.text
    assert 'Meetings booked' not in page.text
    assert 'href="/dashboard"' in client.get('/app').text
    assert 'Results' in client.get('/app').text
    assert 'period=30' in page.text and 'aria-current="page"' in page.text
    with TestClient(create_app(settings, scheduler_enabled=False), base_url='https://testserver', follow_redirects=False) as anon:
        denied = anon.get('/dashboard')
    assert denied.status_code == 303 and denied.headers['location'] == '/login'


def test_dashboard_page_counts_this_business_only(client, settings):
    signup(client)
    seed(settings, datetime.now(timezone.utc))
    page = client.get('/dashboard')
    assert page.status_code == 200
    assert 'People added' in page.text and 'Replied' in page.text and 'Paid' in page.text
    assert '>3</strong>' in page.text
    assert '99999' not in page.text and '$999.99' not in page.text
    assert 'Meetings booked' not in page.text
    assert 'No activity yet' not in page.text
    week = client.get('/dashboard?period=7')
    assert week.status_code == 200
    assert 'period=7' in week.text
    junk = client.get('/dashboard?period=999')
    assert '7 days' in junk.text and 'All time' in junk.text


def test_meetings_card_stays_hidden_until_calendar_is_connected(client, settings):
    signup(client)
    bid = business(settings)['id']
    seed(settings)
    assert 'Meetings booked' not in client.get('/dashboard').text
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET calendar_connected=1 WHERE id=?', (bid,))
        db.execute('INSERT INTO meetings (id,business_id,person_id,created_at) VALUES (?,?,?,?)',
                   ('meet-own', bid, 'own-cold', at(2026, 11, 25, 12)))
    page = client.get('/dashboard?period=all')
    assert 'Meetings booked' in page.text
    assert dashboard(settings, bid, 'all', CURRENT)['meetings_booked'] == 1
    assert dashboard(settings, bid, 'all', CURRENT)['calendar_connected'] is True
    with connect(settings.db_path) as db:
        db.execute("UPDATE meetings SET status='cancelled' WHERE id='meet-own'")
    assert dashboard(settings, bid, 'all', CURRENT)['meetings_booked'] == 0


def test_format_meeting_start_uses_business_timezone():
    assert format_meeting_start('2026-11-25T15:00:00+00:00', 'America/New_York') == 'Nov 25, 10:00 AM EST'
    assert format_meeting_start('2026-11-05T09:30:00Z', 'America/New_York') == 'Nov 5, 4:30 AM EST'
    assert format_meeting_start(None) == ''


def test_person_card_shows_meeting_booked_from_starts_at(client, settings):
    signup(client)
    bid = business(settings)['id']
    pid = add_live_person(settings, bid)
    starts = at(2026, 11, 25, 15)
    with connect(settings.db_path) as db:
        db.execute(
            'INSERT INTO meetings (id,business_id,person_id,status,created_at,starts_at,ends_at,timezone) '
            'VALUES (?,?,?,?,?,?,?,?)',
            ('meet-card', bid, pid, 'booked', now(), starts, at(2026, 11, 25, 15, 30), 'America/New_York'))
    page = client.get('/app/people/' + pid).text
    assert 'Meeting booked' in page and 'Nov 25, 10:00 AM EST' in page
    # The Leads tab lists company names only; a board card shows the meeting once the
    # person is in conversation (a booking always follows a reply, so never in Leads).
    with connect(settings.db_path) as db:
        db.execute("UPDATE people SET stage='in_progress' WHERE id=?", (pid,))
    board = client.get('/app').text
    assert 'Meeting booked' in board and 'Nov 25, 10:00 AM EST' in board


def test_cancelled_or_dateless_meeting_is_hidden_on_the_card(client, settings):
    signup(client)
    bid = business(settings)['id']
    pid = add_live_person(settings, bid)
    with connect(settings.db_path) as db:
        db.execute(
            'INSERT INTO meetings (id,business_id,person_id,status,created_at,starts_at) VALUES (?,?,?,?,?,?)',
            ('meet-cancel', bid, pid, 'cancelled', now(), at(2026, 11, 25, 15)))
    assert 'Meeting booked' not in client.get('/app/people/' + pid).text
    with connect(settings.db_path) as db:
        db.execute("UPDATE meetings SET status='booked', starts_at=NULL WHERE id='meet-cancel'")
    assert 'Meeting booked' not in client.get('/app/people/' + pid).text


def test_internal_metrics_page_is_unchanged(client, settings):
    signup(client)
    seed(settings)
    page = client.get('/app/metrics')
    assert page.status_code == 200
    assert 'What happened.' in page.text and 'First letters' in page.text and 'Tokens' in page.text
    assert 'href="/app/metrics"' in client.get('/app').text
