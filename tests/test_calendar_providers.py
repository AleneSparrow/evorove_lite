"""Calendar providers beyond Google: Outlook (Graph), Apple (CalDAV) and
Calendly (personal token). External APIs are mocked -- no network."""
from datetime import datetime, timedelta, timezone

from app import apple_calendar, calendar, calendly, outlook_calendar
from app.db import connect
from app.settings import decrypt_secret, encrypt_secret
from test_core import client, form, signup  # noqa: F401
from test_guards import DAYTIME, make_business, make_person, settings  # noqa: F401
from test_outlook import enable_microsoft


class FakeResponse:
    def __init__(self, status, payload=None, content=b''):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.content = content or (b'{}' if payload is not None else b'')
        self.text = content.decode() if isinstance(content, bytes) else ''

    def json(self):
        return self._payload


# --- Outlook calendar --------------------------------------------------------------

class FakeGraphCalendar:
    def __init__(self):
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if url == outlook_calendar.TOKEN_URL:
            data = kwargs.get('data') or {}
            assert data['scope'] == outlook_calendar.SCOPE_STRING
            if data.get('grant_type') == 'refresh_token':
                return FakeResponse(200, {'access_token': 'access-1', 'expires_in': 3600})
            assert data['grant_type'] == 'authorization_code' and data['code_verifier']
            return FakeResponse(200, {'access_token': 'access-1', 'refresh_token': 'ms-cal-refresh', 'expires_in': 3600})
        if url == outlook_calendar.GRAPH:
            return FakeResponse(200, {'mail': 'owner@contoso.example'})
        if url == outlook_calendar.GRAPH + '/calendar/getSchedule':
            return FakeResponse(200, {'value': [{'scheduleItems': [
                {'status': 'busy', 'start': {'dateTime': '2026-11-04T15:00:00'},
                 'end': {'dateTime': '2026-11-04T15:30:00'}},
            ]}]})
        if url == outlook_calendar.GRAPH + '/events':
            return FakeResponse(200, {'id': 'graph-event-1'})
        raise AssertionError(method + ' ' + url)


def outlook_calendar_business(settings, **over):
    fields = dict(
        calendar_provider='outlook', calendar_connected=1,
        outlook_cal_address='owner@contoso.example',
        outlook_cal_refresh_token_enc=encrypt_secret(settings, 'ms-cal-refresh', outlook_calendar.REFRESH_PURPOSE),
        outlook_cal_status='connected')
    fields.update(over)
    return make_business(settings, **fields)


def test_outlook_calendar_freebusy_dispatches_from_calendar_freebusy(settings, monkeypatch):
    enable_microsoft(settings)
    outlook_calendar._ACCESS.clear()
    biz = outlook_calendar_business(settings)
    fake = FakeGraphCalendar()
    monkeypatch.setattr(outlook_calendar, 'http_request', fake)
    with connect(settings.db_path) as db:
        busy = calendar.freebusy(db, biz, settings=settings, now=DAYTIME)
    assert busy and busy[0]['start'].startswith('2026-11-04T15:00:00')
    assert any(url == outlook_calendar.GRAPH + '/calendar/getSchedule' for _, url, _ in fake.calls)


def test_outlook_calendar_create_event_dispatches_from_calendar_create_event(settings, monkeypatch):
    enable_microsoft(settings)
    outlook_calendar._ACCESS.clear()
    biz = outlook_calendar_business(settings)
    fake = FakeGraphCalendar()
    monkeypatch.setattr(outlook_calendar, 'http_request', fake)
    person = make_person(settings, business_id=biz['id'], email='lead@clinic.example')
    start = DAYTIME.replace(hour=20)
    with connect(settings.db_path) as db:
        full = calendar.load_business(db, biz['id'])
        event = calendar.create_event(db, full, person, start, start + timedelta(minutes=30), settings=settings)
    assert event['id'] == 'graph-event-1'


def test_outlook_calendar_revoke_clears_outlook_columns(settings):
    enable_microsoft(settings)
    biz = outlook_calendar_business(settings)
    with connect(settings.db_path) as db:
        calendar.revoke(db, biz, settings=settings)
        row = dict(db.execute('SELECT * FROM businesses WHERE id=?', (biz['id'],)).fetchone())
    assert row['calendar_connected'] == 0 and row['calendar_provider'] is None
    assert row['outlook_cal_refresh_token_enc'] is None


# --- Apple calendar ----------------------------------------------------------------

PRINCIPAL_XML = (b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">'
                  b'<d:response><d:href>/principal/</d:href><d:propstat><d:prop>'
                  b'<d:current-user-principal><d:href>/principal/</d:href></d:current-user-principal>'
                  b'</d:prop></d:propstat></d:response></d:multistatus>')
HOME_XML = (b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
            b'<d:response><d:href>/principal/</d:href><d:propstat><d:prop>'
            b'<c:calendar-home-set><d:href>/home/</d:href></c:calendar-home-set>'
            b'</d:prop></d:propstat></d:response></d:multistatus>')
COLLECTION_XML = (b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                   b'<d:response><d:href>/home/calendar/</d:href><d:propstat><d:prop>'
                   b'<d:resourcetype><c:calendar/></d:resourcetype>'
                   b'</d:prop></d:propstat></d:response></d:multistatus>')


def fake_apple_propfind(method, url, **kwargs):
    assert method == 'PROPFIND'
    if url == apple_calendar.BASE:
        return FakeResponse(207, content=PRINCIPAL_XML)
    if url.endswith('/principal/'):
        return FakeResponse(207, content=HOME_XML)
    if url.endswith('/home/'):
        return FakeResponse(207, content=COLLECTION_XML)
    raise AssertionError(url)


def test_apple_calendar_connect_discovers_and_stores_calendar_url(settings, monkeypatch):
    monkeypatch.setattr(apple_calendar.httpx, 'request', fake_apple_propfind)
    biz = make_business(settings, calendar_connected=0, calendar_provider=None)
    apple_calendar.connect_account(settings, biz['id'], 'Owner@icloud.com', 'app-specific-pass')
    with connect(settings.db_path) as db:
        row = dict(db.execute('SELECT * FROM businesses WHERE id=?', (biz['id'],)).fetchone())
    assert row['calendar_provider'] == 'apple' and row['calendar_connected'] == 1
    assert row['apple_cal_address'] == 'owner@icloud.com'
    assert row['apple_cal_url'].endswith('/home/calendar/')
    assert decrypt_secret(settings, row['apple_cal_password_enc'], apple_calendar.APPLE_PURPOSE) == 'app-specific-pass'


def test_apple_calendar_connect_rejects_bad_credentials(settings, monkeypatch):
    def unauthorized(method, url, **kwargs):
        return FakeResponse(401)
    monkeypatch.setattr(apple_calendar.httpx, 'request', unauthorized)
    biz = make_business(settings, calendar_connected=0, calendar_provider=None)
    import pytest
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        apple_calendar.connect_account(settings, biz['id'], 'owner@icloud.com', 'wrong')


def test_apple_calendar_create_event_puts_ics_to_calendar_url(settings, monkeypatch):
    biz = make_business(settings, calendar_connected=1, calendar_provider='apple',
                         apple_cal_address='owner@icloud.com', apple_cal_url='https://caldav.icloud.com/home/calendar/',
                         apple_cal_password_enc=encrypt_secret(settings, 'app-pass', apple_calendar.APPLE_PURPOSE))
    person = make_person(settings, business_id=biz['id'], email='lead@clinic.example')
    puts = []

    def fake_put(url, **kwargs):
        puts.append((url, kwargs))
        return FakeResponse(201)
    monkeypatch.setattr(apple_calendar.httpx, 'put', fake_put)
    start = DAYTIME.replace(hour=20)
    with connect(settings.db_path) as db:
        full = calendar.load_business(db, biz['id'])
        event = calendar.create_event(db, full, person, start, start + timedelta(minutes=30), settings=settings)
    assert event['id']
    assert len(puts) == 1
    url, kwargs = puts[0]
    assert url.startswith('https://caldav.icloud.com/home/calendar/') and url.endswith('.ics')
    assert b'BEGIN:VEVENT' in kwargs['content']


def test_apple_calendar_revoke_clears_apple_columns(settings):
    biz = make_business(settings, calendar_connected=1, calendar_provider='apple',
                         apple_cal_address='owner@icloud.com', apple_cal_url='https://caldav.icloud.com/home/calendar/',
                         apple_cal_password_enc=encrypt_secret(settings, 'app-pass', apple_calendar.APPLE_PURPOSE))
    with connect(settings.db_path) as db:
        calendar.revoke(db, biz, settings=settings)
        row = dict(db.execute('SELECT * FROM businesses WHERE id=?', (biz['id'],)).fetchone())
    assert row['calendar_connected'] == 0 and row['calendar_provider'] is None and row['apple_cal_url'] is None


# --- Calendly ------------------------------------------------------------------------

class FakeCalendlyClient:
    def __init__(self, status=200, scheduling_url='https://calendly.com/owner/30min'):
        self.status = status
        self.scheduling_url = scheduling_url
        self.calls = []

    def get(self, url, headers=None):
        self.calls.append((url, headers))
        if self.status != 200:
            return FakeResponse(self.status)
        return FakeResponse(200, {'resource': {'scheduling_url': self.scheduling_url}})


def test_calendly_connect_verifies_token_and_stores_scheduling_url(settings):
    biz = make_business(settings, calendar_connected=0, calendar_provider=None)
    fake = FakeCalendlyClient()
    url = calendly.connect_account(settings, biz['id'], 'calendly-token-xyz', client=fake)
    assert url == 'https://calendly.com/owner/30min'
    assert fake.calls[0][1]['Authorization'] == 'Bearer calendly-token-xyz'
    with connect(settings.db_path) as db:
        row = dict(db.execute('SELECT * FROM businesses WHERE id=?', (biz['id'],)).fetchone())
    assert row['calendar_provider'] == 'calendly' and row['calendar_connected'] == 1
    assert row['calendly_scheduling_url'] == 'https://calendly.com/owner/30min'


def test_calendly_connect_rejects_bad_token(settings):
    import pytest
    from fastapi import HTTPException
    biz = make_business(settings, calendar_connected=0, calendar_provider=None)
    with pytest.raises(HTTPException):
        calendly.connect_account(settings, biz['id'], 'bad-token', client=FakeCalendlyClient(status=401))


def test_calendly_offer_slots_returns_a_single_link_slot(settings):
    biz = make_business(settings, calendar_connected=1, calendar_provider='calendly',
                         calendly_scheduling_url='https://calendly.com/owner/30min')
    person = make_person(settings, business_id=biz['id'])
    with connect(settings.db_path) as db:
        slots = calendar.offer_slots(db, biz, person, settings=settings)
    assert slots == [{'label': 'Pick a time that works for you', 'link': 'https://calendly.com/owner/30min'}]


def test_with_slots_uses_the_calendly_link_directly(settings):
    from app import outreach
    biz = make_business(settings, calendar_connected=1, calendar_provider='calendly',
                         calendly_scheduling_url='https://calendly.com/owner/30min')
    person = make_person(settings, business_id=biz['id'])
    body = outreach._with_slots('Let us talk.', outreach.BOOK_MEETING, biz, person, settings, None, DAYTIME)
    assert 'https://calendly.com/owner/30min' in body
    assert 'Pick a time that works for you' in body


def test_calendly_revoke_clears_calendly_columns(settings):
    biz = make_business(settings, calendar_connected=1, calendar_provider='calendly',
                         calendly_scheduling_url='https://calendly.com/owner/30min',
                         calendly_token_enc=encrypt_secret(settings, 'tok', calendly.TOKEN_PURPOSE))
    with connect(settings.db_path) as db:
        calendar.revoke(db, biz, settings=settings)
        row = dict(db.execute('SELECT * FROM businesses WHERE id=?', (biz['id'],)).fetchone())
    assert row['calendar_connected'] == 0 and row['calendar_provider'] is None
    assert row['calendly_scheduling_url'] is None


# --- settings page: tiles always visible --------------------------------------------

def test_settings_shows_all_four_calendar_tiles_always(client, settings):
    signup(client)
    page = client.get('/app/settings').text
    calendar_block = page.split('<b>Calendar</b>')[1]
    for label in ('Google', 'Outlook', 'Apple', 'Calendly'):
        assert f'>{label}<' in calendar_block
    # Outlook needs MS_CLIENT_ID/SECRET; Apple and Calendly never need server config.
    assert 'data-unavailable' in calendar_block
    assert 'action="/app/settings/apple-calendar/connect"' in calendar_block
    assert 'action="/app/settings/calendly/connect"' in calendar_block


def test_settings_shows_all_six_email_tiles_always(client, settings):
    signup(client)
    page = client.get('/app/settings').text
    email_block = page.split('id="your-mailbox"')[1].split('<b>Calendar</b>')[0]
    for label in ('Gmail', 'Outlook', 'Yahoo', 'iCloud', 'Zoho', 'Other'):
        assert f'>{label}<' in email_block
