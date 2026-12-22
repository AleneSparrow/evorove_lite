"""Google Calendar: OAuth, free/busy slots, and booking into the meetings table."""
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx
from itsdangerous import URLSafeTimedSerializer

from app import settings as app_settings

SCOPES = (
    'https://www.googleapis.com/auth/calendar.freebusy',
    'https://www.googleapis.com/auth/calendar.events.owned',
    'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
)
AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
REVOKE_URL = 'https://oauth2.googleapis.com/revoke'
CALENDAR_LIST_URL = 'https://www.googleapis.com/calendar/v3/users/me/calendarList'
FREEBUSY_URL = 'https://www.googleapis.com/calendar/v3/freeBusy'
LEAD = timedelta(hours=2)
LOOKAHEAD_DAYS = 14
BOOK_MAX_AGE = timedelta(days=14)
BOOK_TOKEN_BYTES = 16  # 128 bits of url-safe entropy
KINDS = ('phone', 'google_meet', 'in_person')
DURATIONS = (15, 30, 45, 60)
WEEKDAYS = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')


class Disconnected(Exception):
    """Owner revoked access or the token no longer works."""


def configured(settings=None):
    settings = settings or app_settings.load()
    return bool(settings.google_client_id and settings.google_client_secret)


def connected(biz):
    return bool(biz and biz.get('calendar_connected'))


def _tz(name):
    try:
        return ZoneInfo(name or 'UTC')
    except Exception:
        return ZoneInfo('UTC')


def _parse_hhmm(value, default='09:00'):
    try:
        hour, minute = (value or default).split(':')
        hour, minute = int(hour), int(minute)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    except (TypeError, ValueError):
        pass
    hour, minute = default.split(':')
    return int(hour), int(minute)


def _work_days(biz):
    raw = (biz['calendar_work_days'] or '0,1,2,3,4') if biz else '0,1,2,3,4'
    days = []
    for part in raw.split(','):
        part = part.strip()
        if part.isdigit() and 0 <= int(part) <= 6:
            days.append(int(part))
    return days or [0, 1, 2, 3, 4]


def _duration(biz):
    try:
        minutes = int(biz['calendar_duration_min'] if biz else 30)
    except (TypeError, ValueError):
        minutes = 30
    return minutes if minutes in DURATIONS else 30


def _buffer(biz):
    try:
        minutes = int(biz['calendar_buffer_min'] if biz else 15)
    except (TypeError, ValueError):
        minutes = 15
    return max(0, min(minutes, 120))


def _meeting_kind(biz):
    kind = (biz['calendar_meeting_kind'] if biz else 'google_meet') or 'google_meet'
    return kind if kind in KINDS else 'google_meet'


def _parse_google_dt(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).replace('Z', '+00:00')
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _expand_busy(blocks, buffer_min, tz):
    pad = timedelta(minutes=buffer_min)
    out = []
    for block in blocks or []:
        start = _parse_google_dt(block.get('start') if isinstance(block, dict) else None)
        end = _parse_google_dt(block.get('end') if isinstance(block, dict) else None)
        if not start or not end or end <= start:
            continue
        out.append((start.astimezone(tz) - pad, end.astimezone(tz) + pad))
    out.sort()
    return out


def _overlaps(start, end, busy):
    return any(start < busy_end and end > busy_start for busy_start, busy_end in busy)


def booked_busy(db, biz):
    """Booked rows in meetings, as free/busy blocks. Cancelled rows are ignored."""
    duration = timedelta(minutes=_duration(biz))
    blocks = []
    for row in db.execute(
            "SELECT starts_at, ends_at FROM meetings WHERE business_id=? AND status='booked' AND starts_at IS NOT NULL",
            (biz['id'],)):
        start = _parse_google_dt(row['starts_at'])
        end = _parse_google_dt(row['ends_at']) if row['ends_at'] else None
        if start and not end:
            end = start + duration
        if start and end and end > start:
            blocks.append({'start': start, 'end': end})
    return blocks


def _busy(db, biz, settings=None, client=None, now=None):
    return list(freebusy(db, biz, settings=settings, client=client, now=now)) + booked_busy(db, biz)


def open_slots(biz, busy=(), now=None, count=8, buyer_tz=None):
    """Work hours minus Google free/busy minus booked meetings minus buffer, next 14 days."""
    if not connected(biz):
        return []
    owner_tz = _tz(biz['calendar_timezone'])
    display_tz = _tz(buyer_tz or biz['calendar_timezone'])
    now = (now or datetime.now(timezone.utc)).astimezone(owner_tz)
    earliest = now + LEAD
    days = _work_days(biz)
    duration = timedelta(minutes=_duration(biz))
    work_start = _parse_hhmm(biz['calendar_work_start'])
    work_end = _parse_hhmm(biz['calendar_work_end'], '17:00')
    busy_ranges = _expand_busy(busy, _buffer(biz), owner_tz)
    slots = []
    for day_offset in range(LOOKAHEAD_DAYS + 1):
        day = (now + timedelta(days=day_offset)).date()
        if day.weekday() not in days:
            continue
        window_start = datetime.combine(day, datetime.min.time(), owner_tz).replace(
            hour=work_start[0], minute=work_start[1])
        window_end = datetime.combine(day, datetime.min.time(), owner_tz).replace(
            hour=work_end[0], minute=work_end[1])
        if window_end <= window_start:
            continue
        cursor = window_start
        while cursor + duration <= window_end:
            end = cursor + duration
            if cursor >= earliest and not _overlaps(cursor, end, busy_ranges):
                buyer_start = cursor.astimezone(display_tz)
                buyer_end = end.astimezone(display_tz)
                slots.append({
                    'start': cursor.astimezone(timezone.utc),
                    'end': end.astimezone(timezone.utc),
                    'start_local': buyer_start,
                    'end_local': buyer_end,
                    'label': _label(buyer_start, buyer_end, display_tz),
                    'token': _slot_token(cursor, end),
                })
                if len(slots) >= count:
                    return slots
            cursor += duration
    return slots


def _clock(dt):
    hour = dt.hour % 12 or 12
    return f'{hour}:{dt.strftime("%M")} {"AM" if dt.hour < 12 else "PM"}'


def _label(start, end, tz):
    abbrev = start.tzname() or tz.key
    return f'{start.strftime("%a")} {start.day} {start.strftime("%b")}, {_clock(start)}–{_clock(end)} {abbrev}'


def _slot_token(start, end):
    return f'{start.astimezone(timezone.utc).isoformat()}|{end.astimezone(timezone.utc).isoformat()}'


def parse_slot_token(token):
    if not token or '|' not in token:
        return None, None
    start_raw, end_raw = token.split('|', 1)
    return _parse_google_dt(start_raw), _parse_google_dt(end_raw)


def parse_choice(text):
    stripped = (text or '').strip()
    if stripped in {'1', '2', '3'}:
        return int(stripped)
    return None


def offer_slots(db, biz, person, settings=None, client=None, now=None, count=3):
    if not connected(biz):
        return None
    if (biz.get('calendar_provider') or 'google') == 'calendly':
        from . import calendly
        link = calendly.offer_link(biz)
        return [{'label': 'Pick a time that works for you', 'link': link}] if link else []
    busy = _busy(db, biz, settings=settings, client=client, now=now)
    slots = open_slots(biz, busy, now=now, count=count, buyer_tz=person.get('timezone') if person else None)
    if not slots:
        return []
    offer_id = str(uuid.uuid4())
    payload = [{'token': s['token'], 'label': s['label']} for s in slots]
    db.execute(
        'INSERT INTO calendar_offers (id, business_id, person_id, slots, created_at) VALUES (?,?,?,?,?)',
        (offer_id, biz['id'], person['id'], json.dumps(payload), datetime.now(timezone.utc).isoformat()))
    db.commit()
    return slots


def latest_offer(db, person_id):
    row = db.execute(
        'SELECT * FROM calendar_offers WHERE person_id=? ORDER BY created_at DESC, id DESC LIMIT 1',
        (person_id,)).fetchone()
    if not row:
        return None
    return {'id': row['id'], 'slots': json.loads(row['slots'])}


def book(db, biz, person, token, settings=None, client=None, now=None):
    """Re-check free/busy, create the Google event, insert meetings row."""
    fresh = db.execute('SELECT * FROM people WHERE id=?', ((person or {}).get('id'),)).fetchone()
    if fresh:
        person = dict(fresh)
    from .people_card import real_email
    has_reach = any((person.get(key) or '').strip() for key in ('phone', 'preferred_contact', 'contact_value'))
    if not real_email(person.get('email')) and not has_reach:
        return None
    if not connected(biz):
        raise Disconnected('Calendar disconnected')
    start, end = parse_slot_token(token)
    if not start or not end:
        raise ValueError('invalid slot')
    busy = _busy(db, biz, settings=settings, client=client, now=now)
    owner_tz = _tz(biz['calendar_timezone'])
    padded = _expand_busy(busy, _buffer(biz), owner_tz)
    start_owner, end_owner = start.astimezone(owner_tz), end.astimezone(owner_tz)
    if _overlaps(start_owner, end_owner, padded):
        return None
    event = create_event(db, biz, person, start, end, settings=settings, client=client)
    meeting_id = str(uuid.uuid4())
    created = datetime.now(timezone.utc).isoformat()
    guest_tz = (person or {}).get('timezone') or biz['calendar_timezone'] or 'UTC'
    meet_link = event.get('hangoutLink')
    location = biz.get('calendar_location') if _meeting_kind(biz) == 'in_person' else None
    db.execute(
        '''INSERT INTO meetings (id, business_id, person_id, status, created_at, starts_at, ends_at,
           timezone, google_event_id, meet_link, location) VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
        (meeting_id, biz['id'], person['id'], 'booked', created,
         start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat(),
         guest_tz, event.get('id'), meet_link, location))
    db.commit()
    if settings is not None:
        from .notify import meeting_booked
        meeting_booked(settings, biz, person, {
            'starts_at': start.astimezone(timezone.utc).isoformat(),
            'timezone': guest_tz,
        })
    return {
        'id': meeting_id,
        'starts_at': start.astimezone(timezone.utc).isoformat(),
        'ends_at': end.astimezone(timezone.utc).isoformat(),
        'timezone': guest_tz,
        'google_event_id': event.get('id'),
        'meet_link': meet_link,
        'location': location,
        'event': event,
    }


def booked_meeting(db, person_id):
    row = db.execute(
        '''SELECT * FROM meetings WHERE person_id=? AND status='booked'
           ORDER BY COALESCE(starts_at, created_at) DESC, id DESC LIMIT 1''',
        (person_id,)).fetchone()
    return dict(row) if row else None


def format_when(meeting, tz_name=None):
    if not meeting:
        return None
    start = _parse_google_dt(meeting.get('starts_at'))
    if not start:
        return None
    tz = _tz(tz_name or 'UTC')
    local = start.astimezone(tz)
    return local.strftime('%a %-d %b, %-I:%M %p').replace('  0', ' ').replace(' 0', ' ') + f' {local.tzname() or tz.key}'


def authorize_url(settings, state, redirect_uri):
    params = {
        'client_id': settings.google_client_id,
        'redirect_uri': redirect_uri,
        'response_type': 'code',
        'scope': ' '.join(SCOPES),
        'access_type': 'offline',
        'prompt': 'consent',
        'include_granted_scopes': 'false',
        'state': state,
    }
    return f'{AUTH_URL}?{urlencode(params)}'


def exchange_code(settings, code, redirect_uri, client=None):
    http = client or httpx.Client(timeout=20)
    try:
        response = http.post(TOKEN_URL, data={
            'code': code,
            'client_id': settings.google_client_id,
            'client_secret': settings.google_client_secret,
            'redirect_uri': redirect_uri,
            'grant_type': 'authorization_code',
        })
        response.raise_for_status()
        return response.json()
    except httpx.HTTPError as exc:
        raise Disconnected('Calendar disconnected') from exc


def refresh_access(db, biz, settings=None, client=None):
    settings = settings or app_settings.load()
    if not biz or not biz['google_refresh_token_enc']:
        raise Disconnected('Calendar disconnected')
    try:
        refresh = app_settings.decrypt_secret(settings, biz['google_refresh_token_enc'])
    except Exception as exc:
        _mark_disconnected(db, biz['id'])
        raise Disconnected('Calendar disconnected') from exc
    http = client or httpx.Client(timeout=20)
    try:
        response = http.post(TOKEN_URL, data={
            'refresh_token': refresh,
            'client_id': settings.google_client_id,
            'client_secret': settings.google_client_secret,
            'grant_type': 'refresh_token',
        })
        if response.status_code in (400, 401):
            _mark_disconnected(db, biz['id'])
            raise Disconnected('Calendar disconnected')
        response.raise_for_status()
        return response.json()['access_token']
    except Disconnected:
        raise
    except httpx.HTTPError as exc:
        raise Disconnected('Calendar disconnected') from exc


def revoke(db, biz, settings=None, client=None):
    settings = settings or app_settings.load()
    provider = (biz or {}).get('calendar_provider') or 'google'
    if provider == 'outlook':
        from . import outlook_calendar
        return outlook_calendar.revoke(db, biz, settings)
    if provider == 'apple':
        from . import apple_calendar
        return apple_calendar.revoke(db, biz, settings)
    if provider == 'calendly':
        from . import calendly
        return calendly.revoke(db, biz, settings)
    token = None
    if biz and biz['google_refresh_token_enc']:
        try:
            token = app_settings.decrypt_secret(settings, biz['google_refresh_token_enc'])
        except Exception:
            token = None
    if token:
        http = client or httpx.Client(timeout=20)
        try:
            http.post(REVOKE_URL, data={'token': token},
                      headers={'Content-Type': 'application/x-www-form-urlencoded'})
        except httpx.HTTPError:
            pass
    _mark_disconnected(db, biz['id'] if biz else None)
    if biz:
        db.execute("DELETE FROM log WHERE business_id=? AND event='calendar_reconnect_needed'", (biz['id'],))
        db.commit()


def _mark_disconnected(db, business_id):
    if not business_id:
        return
    db.execute(
        '''UPDATE businesses SET calendar_connected=0, google_refresh_token_enc=NULL,
           google_calendar_id=NULL, google_calendar_summary=NULL WHERE id=?''',
        (business_id,))
    db.commit()


def save_connection(db, biz, tokens, settings=None, client=None):
    settings = settings or app_settings.load()
    refresh = tokens.get('refresh_token')
    if not refresh:
        raise Disconnected('Calendar disconnected')
    encrypted = app_settings.encrypt_secret(settings, refresh)
    db.execute(
        'UPDATE businesses SET google_refresh_token_enc=?, calendar_connected=1 WHERE id=?',
        (encrypted, biz['id']))
    db.execute("DELETE FROM log WHERE business_id=? AND event='calendar_reconnect_needed'", (biz['id'],))
    db.commit()
    updated = dict(db.execute('SELECT * FROM businesses WHERE id=?', (biz['id'],)).fetchone())
    calendars = list_calendars(db, updated, settings=settings, client=client)
    primary = next((c for c in calendars if c.get('primary')), calendars[0] if calendars else None)
    if primary:
        db.execute(
            'UPDATE businesses SET google_calendar_id=?, google_calendar_summary=? WHERE id=?',
            (primary['id'], primary.get('summary') or primary['id'], biz['id']))
        db.commit()
    return dict(db.execute('SELECT * FROM businesses WHERE id=?', (biz['id'],)).fetchone())


def _auth_headers(access_token):
    return {'Authorization': f'Bearer {access_token}'}


def list_calendars(db, biz, settings=None, client=None):
    access = refresh_access(db, biz, settings=settings, client=client)
    http = client or httpx.Client(timeout=20)
    try:
        response = http.get(CALENDAR_LIST_URL, headers=_auth_headers(access), params={'minAccessRole': 'owner'})
        if response.status_code in (401, 403):
            _mark_disconnected(db, biz['id'])
            raise Disconnected('Calendar disconnected')
        response.raise_for_status()
        items = response.json().get('items') or []
        return [{'id': i['id'], 'summary': i.get('summary') or i['id'], 'primary': bool(i.get('primary'))} for i in items]
    except Disconnected:
        raise
    except httpx.HTTPError as exc:
        raise Disconnected('Calendar disconnected') from exc


def freebusy(db, biz, settings=None, client=None, now=None):
    provider = biz.get('calendar_provider') or 'google'
    if provider == 'outlook':
        from . import outlook_calendar
        return outlook_calendar.freebusy(db, biz, settings or app_settings.load(),
                                          now or datetime.now(timezone.utc), LOOKAHEAD_DAYS)
    if provider == 'apple':
        from . import apple_calendar
        return apple_calendar.freebusy(db, biz, settings or app_settings.load(),
                                        now or datetime.now(timezone.utc), LOOKAHEAD_DAYS)
    access = refresh_access(db, biz, settings=settings, client=client)
    calendar_id = biz['google_calendar_id'] or 'primary'
    now = now or datetime.now(timezone.utc)
    time_min = now.astimezone(timezone.utc)
    time_max = time_min + timedelta(days=LOOKAHEAD_DAYS)
    http = client or httpx.Client(timeout=20)
    try:
        response = http.post(
            FREEBUSY_URL,
            headers={**_auth_headers(access), 'Content-Type': 'application/json'},
            json={
                'timeMin': time_min.isoformat().replace('+00:00', 'Z'),
                'timeMax': time_max.isoformat().replace('+00:00', 'Z'),
                'items': [{'id': calendar_id}],
            },
        )
        if response.status_code in (401, 403):
            _mark_disconnected(db, biz['id'])
            raise Disconnected('Calendar disconnected')
        response.raise_for_status()
        calendars = (response.json().get('calendars') or {}).get(calendar_id) or {}
        return calendars.get('busy') or []
    except Disconnected:
        raise
    except httpx.HTTPError as exc:
        raise Disconnected('Calendar disconnected') from exc


def _event_description(settings, biz, person, guest):
    """Name, mailbox, fast contact, and the Evorove card. Nothing invented."""
    lines = []
    name = (person.get('name') or '').strip()
    if name and name != 'Website visitor':
        lines.append('Name: ' + name)
    if guest:
        lines.append('Email: ' + guest)
    channel = (person.get('preferred_contact') or '').strip()
    detail = (person.get('contact_value') or person.get('phone') or '').strip()
    if channel or detail:
        lines.append('Fastest contact: ' + ' '.join(part for part in (channel, detail) if part))
    if settings is not None and person.get('id'):
        lines.append('Card: ' + settings.base_url.rstrip('/') + '/app?person=' + person['id'])
    if _meeting_kind(biz) == 'phone':
        lines.append('Phone call')
    return '\n'.join(lines)


def create_event(db, biz, person, start, end, settings=None, client=None):
    provider = biz.get('calendar_provider') or 'google'
    settings = settings or app_settings.load()
    if provider == 'outlook':
        from . import outlook_calendar
        from .people_card import real_email
        description = _event_description(settings, biz, person, real_email((person or {}).get('email')))
        return outlook_calendar.create_event(db, biz, person, start, end, settings, description)
    if provider == 'apple':
        from . import apple_calendar
        from .people_card import real_email
        description = _event_description(settings, biz, person, real_email((person or {}).get('email')))
        return apple_calendar.create_event(db, biz, person, start, end, settings, description)
    access = refresh_access(db, biz, settings=settings, client=client)
    calendar_id = biz['google_calendar_id'] or 'primary'
    kind = _meeting_kind(biz)
    from .people_card import real_email
    guest = real_email((person or {}).get('email'))
    body = {
        'summary': f"Meeting with {person.get('name') or guest or 'guest'}",
        'description': _event_description(settings, biz, person, guest),
        'start': {'dateTime': start.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'), 'timeZone': 'UTC'},
        'end': {'dateTime': end.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'), 'timeZone': 'UTC'},
    }
    if guest:
        body['attendees'] = [{'email': guest}]
    if kind == 'google_meet':
        body['conferenceData'] = {
            'createRequest': {
                'requestId': str(uuid.uuid4()),
                'conferenceSolutionKey': {'type': 'hangoutsMeet'},
            }
        }
    elif kind == 'in_person' and biz.get('calendar_location'):
        body['location'] = biz['calendar_location']
    http = client or httpx.Client(timeout=20)
    params = {'conferenceDataVersion': 1} if kind == 'google_meet' else {}
    if guest:
        params['sendUpdates'] = 'all'
    try:
        response = http.post(
            f'https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events',
            headers={**_auth_headers(access), 'Content-Type': 'application/json'},
            params=params,
            json=body,
        )
        if response.status_code in (401, 403):
            _mark_disconnected(db, biz['id'])
            raise Disconnected('Calendar disconnected')
        response.raise_for_status()
        return response.json()
    except Disconnected:
        raise
    except httpx.HTTPError as exc:
        raise Disconnected('Calendar disconnected') from exc


def save_prefs(db, biz, form):
    days = [str(i) for i in range(7) if form.get(f'day_{i}')]
    if not days:
        raw = form.getlist('work_days') if hasattr(form, 'getlist') else (form.get('work_days') or [])
        if isinstance(raw, str):
            raw = [raw]
        days = [d for d in raw if str(d).isdigit() and 0 <= int(d) <= 6]
    work_days = ','.join(days) or '0,1,2,3,4'
    duration = int(form.get('duration_min') or 30)
    if duration not in DURATIONS:
        duration = 30
    try:
        buffer_min = int(form.get('buffer_min') or 15)
    except (TypeError, ValueError):
        buffer_min = 15
    buffer_min = max(0, min(buffer_min, 120))
    kind = form.get('meeting_kind') or 'google_meet'
    if kind not in KINDS:
        kind = 'google_meet'
    tz_name = (form.get('timezone') or 'America/New_York').strip()
    try:
        ZoneInfo(tz_name)
    except Exception:
        tz_name = 'America/New_York'
    calendar_id = (form.get('calendar_id') or biz['google_calendar_id'] or '').strip() or None
    db.execute(
        '''UPDATE businesses SET calendar_work_days=?, calendar_work_start=?, calendar_work_end=?,
           calendar_duration_min=?, calendar_buffer_min=?, calendar_timezone=?, calendar_meeting_kind=?,
           calendar_location=?, google_calendar_id=?, google_calendar_summary=COALESCE(?, google_calendar_summary)
           WHERE id=?''',
        (work_days, form.get('work_start') or '09:00', form.get('work_end') or '17:00',
         duration, buffer_min, tz_name, kind, (form.get('location') or '').strip() or None,
         calendar_id, form.get('calendar_summary') or None, biz['id']))
    db.commit()


def load_business(db, business_id):
    row = db.execute('SELECT * FROM businesses WHERE id=?', (business_id,)).fetchone()
    return dict(row) if row else None


def issue_book_link(db, settings, business_id, person_id, slot_token, now=None):
    token = secrets.token_urlsafe(BOOK_TOKEN_BYTES)
    created = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    db.execute(
        'INSERT INTO calendar_book_links (token, business_id, person_id, slot_token, created_at) VALUES (?,?,?,?,?)',
        (token, business_id, person_id, slot_token, created))
    db.commit()
    return f'{settings.base_url}/book/{token}'


def load_book_link(db, token, now=None):
    if not token:
        raise ValueError('invalid book token')
    row = db.execute('SELECT * FROM calendar_book_links WHERE token=?', (token,)).fetchone()
    if not row:
        raise ValueError('invalid book token')
    created = _parse_google_dt(row['created_at'])
    moment = now or datetime.now(timezone.utc)
    if created is None or moment - created > BOOK_MAX_AGE:
        raise ValueError('invalid book token')
    return dict(row)


def mark_book_link_used(db, token, now=None):
    used = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    db.execute('UPDATE calendar_book_links SET used_at=? WHERE token=? AND used_at IS NULL', (used, token))
    db.commit()


def book_link(db, settings, business_id, person_id, slot_token, now=None):
    return issue_book_link(db, settings, business_id, person_id, slot_token, now=now)


def oauth_state(settings, business_id):
    return URLSafeTimedSerializer(settings.secret, salt='calendar-oauth').dumps(business_id)


def load_oauth_state(settings, state, max_age=600):
    return URLSafeTimedSerializer(settings.secret, salt='calendar-oauth').loads(state, max_age=max_age)


def settings_view(db, biz, settings):
    notice = None
    calendars = []
    if configured(settings) and connected(biz):
        try:
            full = load_business(db, biz['id'])
            calendars = list_calendars(db, full, settings=settings)
        except Disconnected:
            from .notify import calendar_reconnect
            calendar_reconnect(settings, biz['id'])
            notice = 'Reconnect your calendar'
            biz = {**dict(biz), 'calendar_connected': 0}
    if biz and not connected(biz) and not notice:
        pending = db.execute(
            "SELECT 1 FROM log WHERE business_id=? AND event='calendar_reconnect_needed'",
            (biz['id'],)).fetchone()
        if pending:
            notice = 'Reconnect your calendar'
    days = set((biz.get('calendar_work_days') or '0,1,2,3,4').split(','))
    return {
        'google_configured': configured(settings),
        'calendars': calendars,
        'calendar_notice': notice,
        'work_days': days,
        'weekdays': list(enumerate(WEEKDAYS)),
        'business': {key: value for key, value in dict(biz).items() if not key.endswith('_enc')},
    }
