"""Outlook / Microsoft 365 calendar through Microsoft Graph.

Same shape as app/outlook.py (the mail OAuth), reusing the same MS_CLIENT_ID /
MS_CLIENT_SECRET app registration but a separate grant, state cookie and column
namespace, since an owner may connect Outlook mail and Outlook calendar
independently (or neither, or just one). Scopes are the minimum for free/busy
and booking: Calendars.ReadWrite, offline_access, User.Read.
"""
import base64
import hashlib
import secrets
import time
from datetime import timedelta, timezone

import httpx
from fastapi import HTTPException
from itsdangerous import BadSignature, URLSafeTimedSerializer

from .db import connect
from .settings import decrypt_secret, encrypt_secret

AUTHORITY = 'https://login.microsoftonline.com/common/oauth2/v2.0'
AUTH_URL = AUTHORITY + '/authorize'
TOKEN_URL = AUTHORITY + '/token'
GRAPH = 'https://graph.microsoft.com/v1.0/me'
SCOPES = ('offline_access', 'Calendars.ReadWrite', 'User.Read')
SCOPE_STRING = ' '.join(SCOPES)
REFRESH_PURPOSE = b'evorove:outlook-calendar-refresh:v1'
TIMEOUT = 20
PKCE_COOKIE = 'outlook_cal_pkce'
STATE_COOKIE = 'outlook_cal_oauth'

_ACCESS = {}


class OutlookCalendarAuthError(Exception):
    """Refresh token missing, revoked, or rejected by Microsoft."""


def configured(settings):
    return bool(settings.get('MS_CLIENT_ID').strip() and settings.get('MS_CLIENT_SECRET').strip())


def connected(biz):
    return bool(biz and biz.get('calendar_connected') and biz.get('calendar_provider') == 'outlook')


def redirect_uri(settings):
    return settings.base_url + '/app/settings/outlook-calendar/callback'


def _serializer(settings):
    return URLSafeTimedSerializer(settings.secret, salt='outlook-calendar-oauth')


def _pkce_challenge(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()


def http_request(method, url, **kwargs):
    kwargs.setdefault('timeout', TIMEOUT)
    with httpx.Client(timeout=kwargs.pop('timeout')) as client:
        return client.request(method, url, **kwargs)


def connect_url(settings, user_id, business_id):
    if not configured(settings):
        raise HTTPException(503, 'Outlook calendar connect is not configured')
    verifier, nonce = secrets.token_urlsafe(48), secrets.token_urlsafe(16)
    state = _serializer(settings).dumps({'u': user_id, 'b': business_id, 'n': nonce})
    from urllib.parse import urlencode
    query = urlencode({
        'client_id': settings.get('MS_CLIENT_ID'),
        'redirect_uri': redirect_uri(settings),
        'response_type': 'code',
        'response_mode': 'query',
        'scope': SCOPE_STRING,
        'prompt': 'select_account',
        'state': nonce,
        'code_challenge': _pkce_challenge(verifier),
        'code_challenge_method': 'S256',
    })
    return AUTH_URL + '?' + query, state, verifier


def finish_connect(settings, user, code, state_param, state_cookie, verifier):
    if not configured(settings):
        raise HTTPException(503, 'Outlook calendar connect is not configured')
    try:
        payload = _serializer(settings).loads(state_cookie or '', max_age=600)
    except BadSignature:
        raise HTTPException(400, 'Outlook connect expired. Try again.') from None
    if payload.get('u') != user['id'] or payload.get('b') != user['business_id']:
        raise HTTPException(403, 'Outlook connect does not match this account')
    if not secrets.compare_digest(str(payload.get('n') or ''), state_param or ''):
        raise HTTPException(400, 'Outlook connect expired. Try again.')
    if not code or not verifier:
        raise HTTPException(400, 'Outlook connect was cancelled')
    token = _token_request(settings, {
        'grant_type': 'authorization_code', 'code': code, 'code_verifier': verifier,
        'redirect_uri': redirect_uri(settings)})
    if token is None:
        raise HTTPException(400, 'Microsoft did not complete the connection')
    refresh, access = token.get('refresh_token'), token.get('access_token')
    if not refresh or not access:
        raise HTTPException(400, 'Microsoft did not return a refresh token. Try again.')
    profile = _graph_json('GET', GRAPH, access, params={'$select': 'mail,userPrincipalName'})
    address = (profile.get('mail') or profile.get('userPrincipalName') or '').strip().lower()
    if not address or '@' not in address:
        raise HTTPException(400, 'Microsoft did not return a mailbox address')
    encrypted = encrypt_secret(settings, refresh, REFRESH_PURPOSE)
    with connect(settings.db_path) as db:
        db.execute(
            'UPDATE businesses SET outlook_cal_address=?,outlook_cal_refresh_token_enc=?,outlook_cal_status=?,'
            'calendar_provider=?,calendar_connected=1 WHERE id=?',
            (address, encrypted, 'connected', 'outlook', user['business_id']))
        db.commit()
    _cache_access(user['business_id'], access, token.get('expires_in'))
    return address


def disconnect(settings, business_id):
    _ACCESS.pop(business_id, None)
    with connect(settings.db_path) as db:
        db.execute(
            'UPDATE businesses SET outlook_cal_address=NULL,outlook_cal_refresh_token_enc=NULL,'
            'outlook_cal_status=NULL,calendar_provider=NULL,calendar_connected=0 WHERE id=?', (business_id,))
        db.commit()


def _token_request(settings, data):
    response = http_request('POST', TOKEN_URL, data={
        'client_id': settings.get('MS_CLIENT_ID'),
        'client_secret': settings.get('MS_CLIENT_SECRET'),
        'scope': SCOPE_STRING,
        **data,
    }, headers={'Content-Type': 'application/x-www-form-urlencoded'})
    if response.status_code != 200:
        return None
    try:
        payload = response.json()
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get('error'):
        return None
    return payload


def _cache_access(business_id, token, expires_in):
    try:
        lifetime = int(expires_in or 3600)
    except (TypeError, ValueError):
        lifetime = 3600
    _ACCESS[business_id] = (token, time.time() + max(60, lifetime - 60))


def _access_token(settings, biz):
    business_id = biz['id']
    cached = _ACCESS.get(business_id)
    if cached and cached[0] and cached[1] > time.time():
        return cached[0]
    blob = biz.get('outlook_cal_refresh_token_enc')
    if not blob:
        raise OutlookCalendarAuthError('missing_refresh_token')
    try:
        refresh = decrypt_secret(settings, blob, REFRESH_PURPOSE)
    except Exception as exc:
        raise OutlookCalendarAuthError('refresh_token_unreadable') from exc
    payload = _token_request(settings, {'grant_type': 'refresh_token', 'refresh_token': refresh})
    if payload is None or not payload.get('access_token'):
        raise OutlookCalendarAuthError('invalid_grant')
    rotated = payload.get('refresh_token')
    if rotated and rotated != refresh:
        with connect(settings.db_path) as db:
            db.execute('UPDATE businesses SET outlook_cal_refresh_token_enc=? WHERE id=?',
                       (encrypt_secret(settings, rotated, REFRESH_PURPOSE), business_id))
            db.commit()
    _cache_access(business_id, payload['access_token'], payload.get('expires_in'))
    return payload['access_token']


def _graph_json(method, url, access, *, params=None, json_body=None):
    response = http_request(method, url, headers={'Authorization': 'Bearer ' + access},
                             params=params, json=json_body)
    if response.status_code >= 400:
        raise HTTPException(400, 'Microsoft did not complete the connection')
    if not response.content:
        return {}
    payload = response.json()
    return payload if isinstance(payload, dict) else {}


def freebusy(db, biz, settings, now, lookahead_days):
    access = _access_token(settings, biz)
    time_min = now.astimezone(timezone.utc)
    time_max = time_min + timedelta(days=lookahead_days)
    body = {
        'schedules': [biz.get('outlook_cal_address')],
        'startTime': {'dateTime': time_min.isoformat().replace('+00:00', 'Z'), 'timeZone': 'UTC'},
        'endTime': {'dateTime': time_max.isoformat().replace('+00:00', 'Z'), 'timeZone': 'UTC'},
        'availabilityViewInterval': 30,
    }
    payload = _graph_json('POST', GRAPH + '/calendar/getSchedule', access, json_body=body)
    items = (payload.get('value') or [{}])[0].get('scheduleItems') or []
    busy = []
    for item in items:
        if item.get('status') in ('busy', 'oof', 'tentative'):
            start = (item.get('start') or {}).get('dateTime')
            end = (item.get('end') or {}).get('dateTime')
            if start and end:
                busy.append({'start': start + 'Z' if not start.endswith('Z') else start,
                             'end': end + 'Z' if not end.endswith('Z') else end})
    return busy


def create_event(db, biz, person, start, end, settings, description):
    access = _access_token(settings, biz)
    from .people_card import real_email
    guest = real_email((person or {}).get('email'))
    body = {
        'subject': f"Meeting with {person.get('name') or guest or 'guest'}",
        'body': {'contentType': 'text', 'content': description},
        'start': {'dateTime': start.astimezone(timezone.utc).isoformat().replace('+00:00', ''), 'timeZone': 'UTC'},
        'end': {'dateTime': end.astimezone(timezone.utc).isoformat().replace('+00:00', ''), 'timeZone': 'UTC'},
    }
    if guest:
        body['attendees'] = [{'emailAddress': {'address': guest}, 'type': 'required'}]
    location = biz.get('calendar_location')
    if location and (biz.get('calendar_meeting_kind') or '') == 'in_person':
        body['location'] = {'displayName': location}
    event = _graph_json('POST', GRAPH + '/events', access, json_body=body)
    return {'id': event.get('id'), 'hangoutLink': None}


def revoke(db, biz, settings):
    disconnect(settings, biz['id'] if biz else None)
