"""Google Calendar: slots, booking into meetings, OAuth revoke. Google is mocked."""
import base64
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from app import board, calendar, outreach
from app.db import connect, migrate, now
from app.main import create_app
from app.settings import Settings, encrypt_secret
from test_core import business, client, form, settings, signup
from test_guards import make_business, make_person
from test_outreach import stub_llm


NY = ZoneInfo('America/New_York')


class FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.request = httpx.Request('POST', 'https://www.googleapis.com')

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError('google failed', request=self.request, response=self)


class FakeGoogle:
    def __init__(self, *, busy=(), event=None, refresh_status=200, freebusy_status=200):
        self.busy = list(busy)
        self.event = event or {'id': 'evt-1', 'hangoutLink': 'https://meet.google.com/abc-defg'}
        self.refresh_status = refresh_status
        self.freebusy_status = freebusy_status
        self.created = []
        self.params = []
        self.revoked = False

    def post(self, url, **kwargs):
        if url.endswith('/token'):
            return FakeResp({'access_token': 'access-1', 'refresh_token': 'refresh-1'}, self.refresh_status)
        if url.endswith('/revoke'):
            self.revoked = True
            return FakeResp({})
        if url.endswith('/freeBusy'):
            return FakeResp({'calendars': {'primary': {'busy': self.busy}}}, self.freebusy_status)
        if '/events' in url:
            self.created.append(kwargs.get('json') or {})
            self.params.append(kwargs.get('params') or {})
            return FakeResp(self.event)
        return FakeResp({})

    def get(self, url, **kwargs):
        return FakeResp({'items': [{'id': 'primary', 'summary': 'Work', 'primary': True}]})


@pytest.fixture
def cal_settings(tmp_path):
    settings = Settings({
        'SECRET_KEY': 'test-only-' * 6, 'DB_PATH': str(tmp_path / 'cal.sqlite3'),
        'APP_BASE_URL': 'https://testserver', 'GOOGLE_CLIENT_ID': 'client.apps.googleusercontent.com',
        'GOOGLE_CLIENT_SECRET': 'google-secret',
    })
    migrate(settings.db_path)
    return settings


def attach(settings, bid='biz-1', **over):
    fields = {
        'calendar_connected': 1,
        'google_refresh_token_enc': encrypt_secret(settings, 'refresh-1'),
        'google_calendar_id': 'primary',
        'calendar_timezone': 'America/New_York',
        'calendar_work_days': '0,1,2,3,4',
        'calendar_work_start': '09:00',
        'calendar_work_end': '17:00',
        'calendar_duration_min': 60,
        'calendar_buffer_min': 15,
        'calendar_meeting_kind': 'google_meet',
    }
    fields.update(over)
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET ' + ','.join(f'{k}=?' for k in fields) + ' WHERE id=?',
                   (*fields.values(), bid))
        return dict(db.execute('SELECT * FROM businesses WHERE id=?', (bid,)).fetchone())


def test_open_slots_respect_hours_buffer_and_timezone(cal_settings):
    make_business(cal_settings)
    biz = attach(cal_settings, calendar_buffer_min=15)
    now = datetime(2026, 11, 23, 8, 0, tzinfo=NY)
    busy = [{'start': '2026-11-23T14:00:00-05:00', 'end': '2026-11-23T15:00:00-05:00'}]
    slots = calendar.open_slots(biz, busy, now=now, count=8, buyer_tz='America/Los_Angeles')
    assert slots
    assert all(slot['start_local'].tzinfo.key == 'America/Los_Angeles' for slot in slots)
    owner = [slot['start'].astimezone(NY) for slot in slots]
    assert all(s.hour >= 9 and (s.hour < 17 or (s.hour == 16)) for s in owner)
    blocked = datetime(2026, 11, 23, 14, 0, tzinfo=NY)
    assert all(slot['start'].astimezone(NY) != blocked for slot in slots)
    padded = datetime(2026, 11, 23, 13, 0, tzinfo=NY)
    assert all(slot['start'].astimezone(NY) != padded for slot in slots)


def test_open_slots_start_no_sooner_than_lead_time(cal_settings):
    make_business(cal_settings)
    biz = attach(cal_settings, calendar_duration_min=30, calendar_buffer_min=0)
    now = datetime(2026, 11, 30, 9, 0, tzinfo=NY)
    slots = calendar.open_slots(biz, (), now=now, count=3, buyer_tz='America/New_York')
    assert slots
    earliest = (now + calendar.LEAD).astimezone(timezone.utc)
    assert calendar.LEAD == timedelta(hours=2)
    assert all(slot['start'] >= earliest for slot in slots)
    assert all(slot['start'].astimezone(NY) >= datetime(2026, 11, 30, 11, 0, tzinfo=NY) for slot in slots)


def test_offer_slots_exclude_booked_meetings_and_buffer(cal_settings):
    make_business(cal_settings)
    person = make_person(cal_settings)
    other = make_person(cal_settings, email='other@clinic.example')
    biz = attach(cal_settings, calendar_duration_min=30, calendar_buffer_min=15)
    now = datetime(2026, 11, 30, 8, 0, tzinfo=NY)
    meeting_start = datetime(2026, 11, 30, 12, 0, tzinfo=NY)
    meeting_end = meeting_start + timedelta(minutes=30)
    with connect(cal_settings.db_path) as db:
        db.execute(
            '''INSERT INTO meetings (id,business_id,person_id,status,created_at,starts_at,ends_at,timezone)
               VALUES (?,?,?,?,?,?,?,?)''',
            ('meet-busy', biz['id'], other['id'], 'booked', now.isoformat(),
             meeting_start.astimezone(timezone.utc).isoformat(),
             meeting_end.astimezone(timezone.utc).isoformat(), 'America/New_York'))
        db.execute(
            '''INSERT INTO meetings (id,business_id,person_id,status,created_at,starts_at,ends_at)
               VALUES (?,?,?,?,?,?,?)''',
            ('meet-cancelled', biz['id'], person['id'], 'cancelled', now.isoformat(),
             datetime(2026, 11, 30, 11, 0, tzinfo=NY).astimezone(timezone.utc).isoformat(),
             datetime(2026, 11, 30, 11, 30, tzinfo=NY).astimezone(timezone.utc).isoformat()))
        slots = calendar.offer_slots(db, biz, person, settings=cal_settings, client=FakeGoogle(), now=now, count=8)
    starts = [slot['start'].astimezone(NY) for slot in slots]
    blocked = (
        datetime(2026, 11, 30, 11, 30, tzinfo=NY),
        datetime(2026, 11, 30, 12, 0, tzinfo=NY),
        datetime(2026, 11, 30, 12, 30, tzinfo=NY),
    )
    assert starts
    assert all(stamp not in blocked for stamp in starts)
    assert datetime(2026, 11, 30, 11, 0, tzinfo=NY) in starts
    google = FakeGoogle()
    with connect(cal_settings.db_path) as db:
        taken = calendar.book(
            db, biz, person,
            f'{meeting_start.astimezone(timezone.utc).isoformat()}|{meeting_end.astimezone(timezone.utc).isoformat()}',
            settings=cal_settings, client=google, now=now)
    assert taken is None and not google.created


def test_open_slots_use_meeting_length_from_settings(cal_settings):
    make_business(cal_settings)
    now = datetime(2026, 11, 23, 8, 0, tzinfo=NY)
    half = attach(cal_settings, calendar_duration_min=30, calendar_buffer_min=0)
    slots = calendar.open_slots(half, (), now=now, count=3, buyer_tz='America/New_York')
    assert slots
    assert all(slot['end'] - slot['start'] == timedelta(minutes=30) for slot in slots)
    hour = attach(cal_settings, calendar_duration_min=60, calendar_buffer_min=0)
    long = calendar.open_slots(hour, (), now=now, count=1, buyer_tz='America/New_York')
    assert long and long[0]['end'] - long[0]['start'] == timedelta(minutes=60)


def test_open_slots_follow_dst(cal_settings):
    make_business(cal_settings)
    biz = attach(cal_settings, calendar_buffer_min=0, calendar_duration_min=60)
    now = datetime(2026, 3, 6, 12, 0, tzinfo=NY)
    slots = calendar.open_slots(biz, (), now=now, count=20, buyer_tz='America/New_York')
    before = next(s for s in slots if s['start_local'].date() == datetime(2026, 3, 6).date())
    after = next(s for s in slots if s['start_local'].date() == datetime(2026, 3, 9).date())
    assert before['start_local'].tzname() == 'EST'
    assert after['start_local'].tzname() == 'EDT'


def test_book_writes_meetings_and_busy_on_confirm_returns_none(cal_settings):
    make_business(cal_settings)
    person = make_person(cal_settings)
    biz = attach(cal_settings, calendar_buffer_min=0)
    now = datetime(2026, 11, 23, 8, 0, tzinfo=NY)
    google = FakeGoogle()
    with connect(cal_settings.db_path) as db:
        slots = calendar.offer_slots(db, biz, person, settings=cal_settings, client=google, now=now, count=3)
        taken = FakeGoogle(busy=[{
            'start': slots[0]['start'].isoformat(), 'end': slots[0]['end'].isoformat()}])
        assert calendar.book(db, biz, person, slots[0]['token'], settings=cal_settings, client=taken, now=now) is None
        booked = calendar.book(db, biz, person, slots[1]['token'], settings=cal_settings, client=google, now=now)
    assert booked['google_event_id'] == 'evt-1'
    assert booked['meet_link'] == 'https://meet.google.com/abc-defg'
    assert booked['timezone'] == 'America/New_York'
    with connect(cal_settings.db_path) as db:
        row = db.execute("SELECT * FROM meetings WHERE status='booked'").fetchone()
    assert row['starts_at'].endswith('+00:00') or row['starts_at'].endswith('Z') or '+00:00' in row['starts_at'] or row['starts_at'][10] == 'T'
    assert google.created and google.created[0]['attendees'][0]['email'] == person['email']


def test_revoked_token_disconnects(cal_settings):
    make_business(cal_settings)
    biz = attach(cal_settings)
    google = FakeGoogle(refresh_status=401)
    with connect(cal_settings.db_path) as db:
        with pytest.raises(calendar.Disconnected):
            calendar.refresh_access(db, biz, settings=cal_settings, client=google)
        row = db.execute('SELECT calendar_connected, google_refresh_token_enc FROM businesses WHERE id=?',
                         ('biz-1',)).fetchone()
    assert row['calendar_connected'] == 0 and row['google_refresh_token_enc'] is None


def test_book_meeting_letter_has_a_real_book_link_per_slot(cal_settings):
    from app import outreach
    make_business(cal_settings)
    person = make_person(cal_settings)
    biz = attach(cal_settings, calendar_duration_min=30, calendar_buffer_min=0)
    now = datetime(2026, 11, 23, 8, 0, tzinfo=NY)
    with connect(cal_settings.db_path) as db:
        full = calendar.load_business(db, biz['id'])
    body = outreach.compose_reply(
        full, person, '', dict(outreach.ANALYSIS_FIELDS), outreach.BOOK_MEETING,
        settings=cal_settings, google=FakeGoogle(), now_utc=now)
    assert 'example.invalid' not in body
    assert '/book/placeholder' not in body
    numbered = re.findall(r'(?m)^(\d+)\. .+\n(https://testserver/book/[A-Za-z0-9_-]+)$', body)
    assert numbered
    links = [url for _, url in numbered]
    assert len(links) == int(numbered[-1][0]) == len(set(links))
    with connect(cal_settings.db_path) as db:
        stored = {row[0] for row in db.execute('SELECT token FROM calendar_book_links')}
    assert {url.rsplit('/', 1)[-1] for url in links} <= stored


def test_disconnected_calendar_offers_no_slots(cal_settings):
    make_business(cal_settings)
    person = make_person(cal_settings)
    with connect(cal_settings.db_path) as db:
        biz = dict(db.execute('SELECT * FROM businesses').fetchone())
        assert calendar.offer_slots(db, biz, person, settings=cal_settings, client=FakeGoogle()) is None


def test_settings_shows_connect_and_oauth_scopes(client, settings):
    signup(client)
    page = client.get('/app/settings')
    assert page.status_code == 200
    assert 'Calendar' in page.text
    calendar_block = page.text.split('<b>Calendar</b>')[1]
    assert '>Google<' in calendar_block and 'data-unavailable' in calendar_block
    assert 'action="/app/settings/calendar/connect"' not in calendar_block
    assert 'calendar.freebusy' in calendar.SCOPES[0]
    assert 'calendar.events.owned' in calendar.SCOPES[1]
    assert 'calendar.calendarlist.readonly' in calendar.SCOPES[2]


def test_person_card_and_dashboard_read_meetings(client, settings):
    signup(client)
    bid = business(settings)['id']
    from test_app import add_person
    pid = add_person(settings, bid)
    starts = datetime(2026, 11, 25, 15, tzinfo=timezone.utc).isoformat()
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET calendar_connected=1, calendar_timezone=? WHERE id=?',
                   ('America/New_York', bid))
        db.execute(
            'INSERT INTO meetings (id,business_id,person_id,status,created_at,starts_at,ends_at,timezone) '
            'VALUES (?,?,?,?,?,?,?,?)',
            ('meet-1', bid, pid, 'booked', now(), starts,
             datetime(2026, 11, 25, 15, 30, tzinfo=timezone.utc).isoformat(), 'America/Chicago'))
    card = client.get('/app/people/' + pid).text
    assert 'Meeting booked' in card and 'Nov 25, 10:00 AM EST' in card
    dash = client.get('/dashboard?period=all').text
    assert 'Meetings booked' in dash
    assert board.dashboard(settings, bid, 'all', datetime(2026, 11, 25, 16, tzinfo=timezone.utc))['meetings_booked'] == 1


def test_authorize_url_asks_offline_consent(cal_settings):
    url = calendar.authorize_url(cal_settings, 'state', 'https://testserver/app/settings/calendar/callback')
    assert 'access_type=offline' in url and 'prompt=consent' in url
    assert 'calendar.freebusy' in url


def _token_from(url):
    return url.rsplit('/', 1)[-1]


def test_book_token_is_unguessable_and_hides_payload(cal_settings):
    make_business(cal_settings)
    person = make_person(cal_settings)
    slot = '2026-11-25T15:00:00+00:00|2026-11-25T16:00:00+00:00'
    with connect(cal_settings.db_path) as db:
        first = calendar.issue_book_link(db, cal_settings, 'biz-1', person['id'], slot)
        second = calendar.issue_book_link(db, cal_settings, 'biz-1', person['id'], slot)
    token = _token_from(first)
    padding = '=' * (-len(token) % 4)
    assert len(base64.urlsafe_b64decode(token + padding)) >= 16
    assert first != second
    assert 'biz-1' not in token and person['id'] not in token and slot not in token
    assert person['email'] not in first


def test_book_link_expires_after_fourteen_days(cal_settings):
    make_business(cal_settings)
    person = make_person(cal_settings)
    created = datetime(2026, 11, 1, tzinfo=timezone.utc)
    with connect(cal_settings.db_path) as db:
        token = _token_from(calendar.issue_book_link(
            db, cal_settings, 'biz-1', person['id'], 'slot', now=created))
        assert calendar.load_book_link(db, token, now=created + timedelta(days=14))
        with pytest.raises(ValueError, match='invalid book token'):
            calendar.load_book_link(db, token, now=created + timedelta(days=14, seconds=1))


def test_book_page_shows_only_free_time_and_business_name(client, settings, monkeypatch):
    signup(client)
    bid = business(settings)['id']
    from test_app import add_person
    pid = add_person(settings, bid)
    attach(settings, bid)
    start = datetime.now(timezone.utc) + timedelta(days=1)
    slot = f'{start.isoformat()}|{(start + timedelta(hours=1)).isoformat()}'
    with connect(settings.db_path) as db:
        token = _token_from(calendar.issue_book_link(db, settings, bid, pid, slot))
    page = client.get('/book/' + token)
    assert page.status_code == 200
    assert 'Acme' in page.text
    assert calendar.format_when({'starts_at': start.isoformat()}, 'America/New_York') in page.text
    assert 'Confirm this time' in page.text
    assert 'owner@example.com' not in page.text
    assert pid + '@example.com' not in page.text
    assert 'google_refresh' not in page.text
    assert 'Busy' not in page.text
    assert 'Team standup' not in page.text


def test_book_link_expires_after_booking(client, settings, monkeypatch):
    signup(client)
    bid = business(settings)['id']
    from test_app import add_person
    pid = add_person(settings, bid)
    attach(settings, bid)
    start = datetime.now(timezone.utc) + timedelta(days=1)
    slot = f'{start.isoformat()}|{(start + timedelta(hours=1)).isoformat()}'
    with connect(settings.db_path) as db:
        token = _token_from(calendar.issue_book_link(db, settings, bid, pid, slot))

    def fake_book(db, biz, person, slot_token, settings=None, client=None, now=None):
        stamp = datetime.now(timezone.utc).isoformat()
        db.execute(
            '''INSERT INTO meetings (id,business_id,person_id,status,created_at,starts_at,ends_at,timezone,meet_link)
               VALUES (?,?,?,?,?,?,?,?,?)''',
            ('meet-book', biz['id'], person['id'], 'booked', stamp, start.isoformat(),
             (start + timedelta(hours=1)).isoformat(), 'America/New_York', 'https://meet.google.com/abc-defg'))
        db.commit()
        return {'starts_at': start.isoformat(), 'meet_link': 'https://meet.google.com/abc-defg'}

    monkeypatch.setattr(calendar, 'book', fake_book)
    booked = form(client, '/book/' + token)
    assert booked.status_code == 200 and 'You are booked' in booked.text
    with connect(settings.db_path) as db:
        assert db.execute('SELECT used_at FROM calendar_book_links WHERE token=?', (token,)).fetchone()[0]
    again = client.get('/book/' + token)
    assert again.status_code == 200
    assert 'already has a time' in again.text
    assert 'Book this time' not in again.text
    csrf = re.search('name="csrf" value="([^"]+)"', client.get('/app/settings').text)[1]
    retry = client.post('/book/' + token, data={'csrf': csrf})
    assert retry.status_code == 200 and 'Book this time' not in retry.text
    with connect(settings.db_path) as db:
        assert db.execute("SELECT count(*) FROM meetings WHERE status='booked'").fetchone()[0] == 1


def test_book_page_rate_limits_by_ip(settings):
    with TestClient(create_app(settings, scheduler_enabled=False),
                    base_url='https://testserver', client=('127.0.0.1', 123)) as http:
        headers = {'CF-Connecting-IP': '203.0.113.9'}
        last = None
        for index in range(31):
            last = http.get(f'/book/missing-{index}', headers=headers)
        assert last.status_code == 429
        other = http.get('/book/missing-other', headers={'CF-Connecting-IP': '203.0.113.10'})
        assert other.status_code == 404


def _book_letter(cal_settings, person, biz, *, now=None, google=None, body='Here are the next times that work.'):
    return outreach.compose_reply(
        biz, person, 'Can we meet this week?',
        {**outreach.ANALYSIS_FIELDS, 'wants_meeting': True}, outreach.BOOK_MEETING,
        llm=stub_llm(body=body), settings=cal_settings, google=google or FakeGoogle(),
        now_utc=now or datetime(2026, 11, 23, 8, 0, tzinfo=NY))


def test_book_meeting_letter_gives_each_slot_a_real_link(cal_settings):
    make_business(cal_settings)
    person = make_person(cal_settings)
    biz = attach(cal_settings, calendar_buffer_min=0, calendar_duration_min=30)
    letter = _book_letter(cal_settings, person, biz)
    assert 'example.invalid' not in letter and '/book/placeholder' not in letter
    links = re.findall(r'https://testserver/book/([A-Za-z0-9_-]+)', letter)
    numbered = re.findall(r'(?m)^(\d+)\. ', letter)
    assert links and len(links) == len(numbered) == len(set(links))
    with connect(cal_settings.db_path) as db:
        stored = {row[0] for row in db.execute(
            'SELECT token FROM calendar_book_links WHERE person_id=?', (person['id'],))}
    assert stored == set(links)
    for token in links:
        padding = '=' * (-len(token) % 4)
        assert len(base64.urlsafe_b64decode(token + padding)) >= 16


def test_slot_choice_line_matches_offered_count():
    assert outreach.slot_choice_line(1) == 'Reply with 1, or open a link to confirm.'
    assert outreach.slot_choice_line(2) == 'Reply with 1 or 2, or open a link to confirm.'
    assert outreach.slot_choice_line(3) == 'Reply with 1, 2 or 3, or open a link to confirm.'


def test_book_meeting_letter_reply_prompt_follows_slot_count(cal_settings, monkeypatch):
    make_business(cal_settings)
    person = make_person(cal_settings)
    biz = attach(cal_settings)
    slots = [
        {'token': 'slot-a', 'label': 'Wed 25 Nov, 10:00 AM–10:30 AM EST'},
        {'token': 'slot-b', 'label': 'Wed 25 Nov, 10:30 AM–11:00 AM EST'},
    ]
    monkeypatch.setattr(calendar, 'offer_slots', lambda *args, **kwargs: slots)
    letter = _book_letter(
        cal_settings, person, biz,
        body='Here are the next times that work. Reply with 1, 2 or 3, or open a link to confirm.')
    assert 'Reply with 1 or 2, or open a link to confirm.' in letter
    assert '1, 2 or 3' not in letter
    assert letter.count('/book/') == 2


def test_revoked_calendar_stays_out_of_buyer_text(client, settings, monkeypatch):
    from app import notify, widget
    from app.keys import store
    from test_app import add_person

    signup(client)
    bid = business(settings)['id']
    store(settings, bid, 'sk-ant-test-xxxx')
    pid = add_person(settings, bid)
    attach(settings, bid)
    mailed = []

    def capture(settings_, recipient, subject, body):
        mailed.append((recipient, subject, body))
        return True

    monkeypatch.setattr(notify, 'system_email', capture)
    google = FakeGoogle(refresh_status=401)

    def fake_ask(system, user, *, purpose, business_id, schema=None, **kwargs):
        if purpose == 'sales_analysis':
            return dict(outreach.ANALYSIS_FIELDS, problem='hiring', desired_outcome='faster replies',
                        wants_meeting=True)
        return {'body': 'Here are the next times that work.'}

    monkeypatch.setattr('app.llm.ask', fake_ask)
    with connect(settings.db_path) as db:
        full = calendar.load_business(db, bid)
        person = dict(db.execute('SELECT * FROM people WHERE id=?', (pid,)).fetchone())
        db.execute(
            "INSERT INTO messages(id,person_id,direction,body,move,created_at) VALUES (?,?,?,?,?,?)",
            ('confirm-1', pid, 'out', 'So I have it right?', 'confirm_need', now()))
    letter = outreach.compose_reply(
        full, person, 'Can we schedule a call?',
        dict(outreach.ANALYSIS_FIELDS, wants_meeting=True), outreach.BOOK_MEETING,
        settings=settings, google=google)
    attach(settings, bid)
    move, chat_body = outreach.next_reply(
        full, person, {'body': 'Can we schedule a call?', 'channel': 'chat'},
        settings=settings, google=FakeGoogle(refresh_status=401))
    key = widget.ensure_key(settings, bid)
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET widget_enabled=1, widget_sites=? WHERE id=?', ('shop.example', bid))
    widget.accept(settings, 'https://shop.example', '203.0.113.40',
                  {'key': key, 'text': 'Can we schedule a call?'})
    with connect(settings.db_path) as db:
        outgoing = [row[0] for row in db.execute(
            "SELECT body FROM messages WHERE direction='out'")]
    outgoing.extend((letter, chat_body))
    assert all('Calendar disconnected' not in text for text in outgoing)
    assert outreach.CALENDAR_HOLD in letter
    assert outreach.CALENDAR_HOLD in chat_body
    assert '/book/' not in letter and '/book/' not in chat_body
    assert mailed == [('owner@example.com', 'Reconnect your calendar', mailed[0][2])]
    assert 'Calendar disconnected' not in mailed[0][2]
    page = client.get('/app/settings')
    assert 'Reconnect your calendar' in page.text
    outreach.compose_reply(
        full, person, 'Can we schedule a call?',
        dict(outreach.ANALYSIS_FIELDS, wants_meeting=True), outreach.BOOK_MEETING,
        settings=settings, google=FakeGoogle(refresh_status=401))
    assert len(mailed) == 1

