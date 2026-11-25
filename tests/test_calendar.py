"""Google Calendar: slots, booking into meetings, OAuth revoke. Google is mocked."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import board, calendar
from app.db import connect, migrate, now
from app.settings import Settings, encrypt_secret
from test_core import business, client, form, settings, signup
from test_guards import make_business, make_person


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
    assert 'Google Calendar is not configured on this server.' in page.text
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
