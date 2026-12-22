"""Apple (iCloud) calendar through CalDAV -- an Apple ID plus an app-specific
password, not OAuth, so there is nothing to register or configure on the
server: the tile is always clickable. A minimal hand-rolled CalDAV client
(principal discovery, free-busy-query REPORT, event creation by PUTting an
ICS file) since requirements.txt carries no CalDAV/icalendar package.
"""
import re
import uuid
from datetime import timezone
from urllib.parse import urljoin
from xml.etree import ElementTree

import httpx
from fastapi import HTTPException

from .db import connect
from .settings import decrypt_secret, encrypt_secret

BASE = 'https://caldav.icloud.com/'
TIMEOUT = 20
NS = {'d': 'DAV:', 'c': 'urn:ietf:params:xml:ns:caldav'}
APPLE_PURPOSE = b'evorove:apple-calendar-password:v1'


class AppleCalendarError(Exception):
    """Bad Apple ID / app password, or iCloud did not answer as expected."""


def configured(settings=None):
    return True  # no app registration needed -- credentials are entered per business


def connected(biz):
    return bool(biz and biz.get('calendar_connected') and biz.get('calendar_provider') == 'apple')


def _auth(address, password):
    return httpx.BasicAuth(address, password)


def _propfind(url, auth, body, depth='0'):
    response = httpx.request(
        'PROPFIND', url, auth=auth, timeout=TIMEOUT,
        headers={'Depth': depth, 'Content-Type': 'application/xml; charset=utf-8'},
        content=body)
    if response.status_code == 401:
        raise AppleCalendarError('invalid_credentials')
    if response.status_code not in (207, 200):
        raise AppleCalendarError('caldav_error')
    return ElementTree.fromstring(response.content)


def _href(tree, tag):
    el = tree.find('.//d:' + tag + '/d:href', NS)
    if el is None:
        el = tree.find('.//c:' + tag + '/d:href', NS)
    return el.text if el is not None else None


def _discover_calendar_url(address, password):
    auth = _auth(address, password)
    root = _propfind(BASE, auth, b'<?xml version="1.0"?>'
                      b'<d:propfind xmlns:d="DAV:"><d:prop><d:current-user-principal/></d:prop></d:propfind>')
    principal_href = _href(root, 'current-user-principal')
    if not principal_href:
        raise AppleCalendarError('no_principal')
    principal_url = urljoin(BASE, principal_href)
    root = _propfind(principal_url, auth, b'<?xml version="1.0"?>'
                      b'<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                      b'<d:prop><c:calendar-home-set/></d:prop></d:propfind>')
    home_href = _href(root, 'calendar-home-set')
    if not home_href:
        raise AppleCalendarError('no_calendar_home')
    home_url = urljoin(BASE, home_href)
    root = _propfind(home_url, auth, b'<?xml version="1.0"?>'
                      b'<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                      b'<d:prop><d:resourcetype/><c:supported-calendar-component-set/></d:prop></d:propfind>',
                      depth='1')
    for response in root.findall('.//d:response', NS):
        href = response.find('d:href', NS)
        resourcetype = response.find('.//d:resourcetype', NS)
        if href is None or resourcetype is None:
            continue
        is_calendar = resourcetype.find('c:calendar', NS) is not None
        is_special = (resourcetype.find('c:schedule-inbox', NS) is not None
                      or resourcetype.find('c:schedule-outbox', NS) is not None)
        if is_calendar and not is_special:
            return urljoin(BASE, href.text)
    raise AppleCalendarError('no_writable_calendar')


def connect_account(settings, business_id, address, app_password):
    """Verify the Apple ID + app password and store the connection."""
    address = (address or '').strip().lower()
    if not address or '@' not in address or not (app_password or '').strip():
        raise HTTPException(400, 'Enter your Apple ID and an app-specific password')
    try:
        calendar_url = _discover_calendar_url(address, app_password)
    except AppleCalendarError as exc:
        if exc.args[0] == 'invalid_credentials':
            raise HTTPException(400, 'Apple did not accept that Apple ID or app password') from exc
        raise HTTPException(400, 'Could not reach your iCloud calendar') from exc
    encrypted = encrypt_secret(settings, app_password, APPLE_PURPOSE)
    with connect(settings.db_path) as db:
        db.execute(
            'UPDATE businesses SET apple_cal_address=?,apple_cal_password_enc=?,apple_cal_url=?,'
            'calendar_provider=?,calendar_connected=1 WHERE id=?',
            (address, encrypted, calendar_url, 'apple', business_id))
        db.commit()
    return address


def disconnect(settings, business_id):
    with connect(settings.db_path) as db:
        db.execute(
            'UPDATE businesses SET apple_cal_address=NULL,apple_cal_password_enc=NULL,apple_cal_url=NULL,'
            'calendar_provider=NULL,calendar_connected=0 WHERE id=?', (business_id,))
        db.commit()


def _credentials(settings, biz):
    address = biz.get('apple_cal_address')
    blob = biz.get('apple_cal_password_enc')
    if not address or not blob:
        raise AppleCalendarError('not_connected')
    return address, decrypt_secret(settings, blob, APPLE_PURPOSE)


def _ics_stamp(dt):
    return dt.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')


def freebusy(db, biz, settings, now, lookahead_days):
    from datetime import timedelta
    address, password = _credentials(settings, biz)
    calendar_url = biz.get('apple_cal_url')
    if not calendar_url:
        return []
    start, end = _ics_stamp(now), _ics_stamp(now + timedelta(days=lookahead_days))
    body = (
        '<?xml version="1.0"?>'
        '<C:free-busy-query xmlns:C="urn:ietf:params:xml:ns:caldav">'
        f'<C:time-range start="{start}" end="{end}"/>'
        '</C:free-busy-query>'
    ).encode()
    response = httpx.request(
        'REPORT', calendar_url, auth=_auth(address, password), timeout=TIMEOUT,
        headers={'Depth': '0', 'Content-Type': 'application/xml; charset=utf-8'}, content=body)
    if response.status_code not in (200, 207):
        raise AppleCalendarError('freebusy_failed')
    text = response.text
    busy = []
    for line in re.findall(r'FREEBUSY[^:\r\n]*:([^\r\n]+)', text):
        for period in line.split(','):
            if '/' not in period:
                continue
            period_start, period_end = period.strip().split('/', 1)
            busy.append({'start': period_start, 'end': period_end})
    return busy


def create_event(db, biz, person, start, end, settings, description):
    address, password = _credentials(settings, biz)
    calendar_url = biz.get('apple_cal_url')
    if not calendar_url:
        raise AppleCalendarError('not_connected')
    from .people_card import real_email
    guest = real_email((person or {}).get('email'))
    uid = str(uuid.uuid4())
    summary = f"Meeting with {person.get('name') or guest or 'guest'}"
    lines = [
        'BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//Evorove//Calendar//EN',
        'BEGIN:VEVENT', f'UID:{uid}', f'DTSTAMP:{_ics_stamp(start)}',
        f'DTSTART:{_ics_stamp(start)}', f'DTEND:{_ics_stamp(end)}',
        f'SUMMARY:{summary}',
    ]
    if description:
        lines.append('DESCRIPTION:' + description.replace('\n', '\\n'))
    if guest:
        lines.append(f'ATTENDEE;CN={guest}:mailto:{guest}')
    lines += ['END:VEVENT', 'END:VCALENDAR']
    ics = '\r\n'.join(lines) + '\r\n'
    event_url = calendar_url.rstrip('/') + f'/{uid}.ics'
    response = httpx.put(
        event_url, auth=_auth(address, password), timeout=TIMEOUT,
        headers={'Content-Type': 'text/calendar; charset=utf-8', 'If-None-Match': '*'},
        content=ics.encode())
    if response.status_code not in (200, 201, 204):
        raise AppleCalendarError('event_create_failed')
    return {'id': uid, 'hangoutLink': None}


def revoke(db, biz, settings):
    disconnect(settings, biz['id'] if biz else None)
