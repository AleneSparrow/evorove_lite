"""Outlook / Microsoft 365 mailbox through Microsoft Graph, not SMTP/IMAP.

Same shape as app/gmail.py: a separate grant from signing in to the site (it uses the
same MS_CLIENT_ID / MS_CLIENT_SECRET app registration), state + PKCE in short-lived
cookies, tenant "common". Delegated scopes are the minimum that can send a letter and
read the reply: Mail.Send, Mail.Read, User.Read (to learn the address) and
offline_access (for a refresh token). The refresh token is encrypted with its own
purpose key; access tokens live in memory only.

Sending posts the whole MIME message to /me/sendMail, so From, In-Reply-To, References
and the List-Unsubscribe headers built by outreach go out unchanged. Reading lists new
inbox messages after a receivedDateTime cursor and downloads each as raw MIME, which
outreach.parse_email turns into the same dict as Gmail and IMAP.
"""
import base64
import hashlib
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

import httpx
from fastapi import HTTPException
from itsdangerous import BadSignature, URLSafeTimedSerializer

from . import notify
from .db import connect, now
from .settings import decrypt_secret, encrypt_secret

AUTHORITY = 'https://login.microsoftonline.com/common/oauth2/v2.0'
AUTH_URL = AUTHORITY + '/authorize'
TOKEN_URL = AUTHORITY + '/token'
GRAPH = 'https://graph.microsoft.com/v1.0/me'
SCOPES = ('offline_access', 'Mail.Send', 'Mail.Read', 'User.Read')
SCOPE_STRING = ' '.join(SCOPES)
REFRESH_PURPOSE = b'evorove:outlook-refresh:v1'
TIMEOUT = 20
STATE_COOKIE = 'outlook_oauth'
PKCE_COOKIE = 'outlook_pkce'
STATUS_CONNECTED = 'connected'
STATUS_RECONNECT = 'reconnect_needed'
MAX_PER_POLL = 50

_ACCESS = {}


class OutlookAuthError(Exception):
    """Refresh token missing, revoked, or rejected by Microsoft."""


def _field(row, key):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def configured(settings):
    return bool(settings.get('MS_CLIENT_ID').strip() and settings.get('MS_CLIENT_SECRET').strip())


def is_connected(business):
    return bool(business and _field(business, 'outlook_status') == STATUS_CONNECTED
                and _field(business, 'outlook_refresh_token_enc'))


def needs_reconnect(business):
    return bool(business and _field(business, 'outlook_status') == STATUS_RECONNECT)


def from_address(business):
    return (_field(business, 'outlook_address') or '').strip()


def redirect_uri(settings):
    return settings.base_url + '/app/settings/outlook/callback'


def _serializer(settings):
    return URLSafeTimedSerializer(settings.secret, salt='outlook-oauth')


def _pkce_challenge(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()


def http_request(method, url, **kwargs):
    kwargs.setdefault('timeout', TIMEOUT)
    with httpx.Client(timeout=kwargs.pop('timeout')) as client:
        return client.request(method, url, **kwargs)


def connect_url(settings, user_id, business_id):
    """Authorization URL plus the cookie values that bind the callback to this owner."""
    if not configured(settings):
        raise HTTPException(503, 'Outlook connect is not configured')
    verifier, nonce = secrets.token_urlsafe(48), secrets.token_urlsafe(16)
    state = _serializer(settings).dumps({'u': user_id, 'b': business_id, 'n': nonce})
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
        raise HTTPException(503, 'Outlook connect is not configured')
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
    _store_connection(settings, user['business_id'], address, refresh, access, token.get('expires_in'))
    return address


def disconnect(settings, business_id):
    # Graph has no per-token revoke for delegated consent; the owner removes the app
    # from their Microsoft account page. Locally the grant is forgotten at once.
    _ACCESS.pop(business_id, None)
    with connect(settings.db_path) as db:
        db.execute(
            'UPDATE businesses SET outlook_address=NULL,outlook_refresh_token_enc=NULL,outlook_status=NULL,'
            'outlook_cursor=NULL,outlook_reconnect_notified_at=NULL,'
            'mailbox_first_sent_at=NULL,mailbox_generation=mailbox_generation+1 WHERE id=?', (business_id,))


def send_message(settings, business, message):
    """POST /me/sendMail with the MIME message. Graph answers 202 with no body."""
    raw = base64.b64encode(message.as_bytes())
    _graph_call('POST', GRAPH + '/sendMail', settings, business, content=raw,
                headers={'Content-Type': 'text/plain'})


def fetch_messages(settings, business, cursor):
    """New inbox messages received after cursor. The first call only records where the
    inbox is, so old mail is never mistaken for a reply. Returns (messages, new_cursor)."""
    if not cursor:
        _access_token(settings, business)  # prove the grant works before marking the start
        return [], _stamp(datetime.now(timezone.utc))
    listing = _graph_call('GET', GRAPH + '/mailFolders/inbox/messages', settings, business, params={
        '$filter': 'receivedDateTime gt ' + cursor,
        '$orderby': 'receivedDateTime asc',
        '$select': 'id,receivedDateTime,isDraft,webLink',
        '$top': str(MAX_PER_POLL),
    }).json()
    from . import outreach
    parsed, newest = [], cursor
    for item in (listing.get('value') or [])[:MAX_PER_POLL]:
        message_id, received = item.get('id'), item.get('receivedDateTime') or ''
        if received:
            newest = received
        if not message_id or item.get('isDraft'):
            continue
        response = _graph_call('GET', GRAPH + '/messages/' + message_id + '/$value', settings, business)
        if not response.content:
            continue
        message = outreach.parse_email(message_id, response.content)
        message['outlook_id'] = message_id
        message['web_link'] = item.get('webLink')
        parsed.append(message)
    return parsed, newest


def mark_reconnect_needed(settings, business):
    """Pause sending, show Reconnect needed, email the owner once via Resend."""
    business_id = business['id']
    _ACCESS.pop(business_id, None)
    with connect(settings.db_path) as db:
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('SELECT * FROM businesses WHERE id=?', (business_id,)).fetchone()
        if not current:
            return False
        already = current['outlook_status'] == STATUS_RECONNECT and current['outlook_reconnect_notified_at']
        db.execute("UPDATE businesses SET outlook_status=?,outreach_paused=1 WHERE id=?",
                   (STATUS_RECONNECT, business_id))
        db.execute("INSERT INTO log(business_id,event,detail,created_at) VALUES (?,'outlook_reconnect_needed',?,?)",
                   (business_id, (current['outlook_address'] or '')[:200], now()))
        if already:
            return False
        owner = db.execute("SELECT email FROM users WHERE business_id=? AND role='owner' ORDER BY created_at,id LIMIT 1",
                           (business_id,)).fetchone()
        db.execute('UPDATE businesses SET outlook_reconnect_notified_at=? WHERE id=?', (now(), business_id))
    address = current['outlook_address'] or 'your Outlook account'
    if owner:
        body = (
            'Evorove can no longer send or read mail for %s.\n\n'
            'Outreach is paused. Open Settings, click Connect Outlook / Microsoft 365, then turn the agent back on:\n%s\n'
        ) % (address, settings.base_url + '/app/settings')
        try:
            notify.system_email(settings, owner['email'], 'Reconnect Outlook for Evorove', body)
        except Exception:
            with connect(settings.db_path) as db:
                db.execute("INSERT INTO log(business_id,event,detail,created_at) VALUES (?,'outlook_reconnect_mail_failed','System SMTP delivery failed',?)",
                           (business_id, now()))
    return True


# --- internals -------------------------------------------------------------------

def _stamp(moment):
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _store_connection(settings, business_id, address, refresh, access, expires_in):
    encrypted = encrypt_secret(settings, refresh, REFRESH_PURPOSE)
    with connect(settings.db_path) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute(
            'UPDATE businesses SET outlook_address=?,outlook_refresh_token_enc=?,outlook_status=?,outlook_cursor=NULL,'
            'outlook_reconnect_notified_at=NULL,mailbox_first_sent_at=NULL,mailbox_generation=mailbox_generation+1 '
            'WHERE id=?', (address, encrypted, STATUS_CONNECTED, business_id))
    _cache_access(business_id, access, expires_in)


def _token_request(settings, data):
    """Token endpoint call. Returns the JSON payload, or None when Microsoft refused."""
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


def _access_token(settings, business):
    business_id = business['id']
    cached = _ACCESS.get(business_id)
    if cached and cached[0] and cached[1] > time.time():
        return cached[0]
    blob = _field(business, 'outlook_refresh_token_enc')
    if not blob:
        raise OutlookAuthError('missing_refresh_token')
    try:
        refresh = decrypt_secret(settings, blob, REFRESH_PURPOSE)
    except Exception as exc:
        raise OutlookAuthError('refresh_token_unreadable') from exc
    payload = _token_request(settings, {'grant_type': 'refresh_token', 'refresh_token': refresh})
    # invalid_grant (revoked, expired, password changed, consent removed) and any other
    # refusal mean the owner must connect again.
    if payload is None or not payload.get('access_token'):
        raise OutlookAuthError('invalid_grant')
    rotated = payload.get('refresh_token')
    if rotated and rotated != refresh:
        # Microsoft may rotate the refresh token; keep the newest one.
        with connect(settings.db_path) as db:
            db.execute('UPDATE businesses SET outlook_refresh_token_enc=? WHERE id=? AND outlook_status=?',
                       (encrypt_secret(settings, rotated, REFRESH_PURPOSE), business_id, STATUS_CONNECTED))
    _cache_access(business_id, payload['access_token'], payload.get('expires_in'))
    return payload['access_token']


def _graph_call(method, url, settings, business, **kwargs):
    headers = dict(kwargs.pop('headers', None) or {})
    access = _access_token(settings, business)
    response = http_request(method, url, headers={**headers, 'Authorization': 'Bearer ' + access}, **kwargs)
    if response.status_code == 401:
        _ACCESS.pop(business['id'], None)
        access = _access_token(settings, business)
        response = http_request(method, url, headers={**headers, 'Authorization': 'Bearer ' + access}, **kwargs)
    if response.status_code in {401, 403}:
        raise OutlookAuthError('graph_unauthorized')
    if response.status_code >= 400:
        raise RuntimeError('graph_http_%s' % response.status_code)
    return response


def _graph_json(method, url, access, *, params=None):
    response = http_request(method, url, headers={'Authorization': 'Bearer ' + access}, params=params)
    if response.status_code >= 400:
        raise HTTPException(400, 'Microsoft did not complete the connection')
    payload = response.json()
    if not isinstance(payload, dict):
        raise HTTPException(400, 'Microsoft did not complete the connection')
    return payload
