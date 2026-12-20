"""Gmail OAuth mailbox: send and read through Google, not SMTP/IMAP.

A separate grant from signing in to the site. Scopes are the minimum that can
send a letter and read the reply: gmail.send (sensitive) and gmail.readonly
(restricted). The refresh token is stored with the same Fernet cipher as
mailbox passwords. Access tokens are kept in memory only.
"""
import base64
import hashlib
import secrets
import time
from urllib.parse import urlencode

import httpx
from fastapi import HTTPException
from itsdangerous import BadSignature, URLSafeTimedSerializer

from . import notify, outlook
from .db import connect, now
from .settings import decrypt_password, encrypt_password

SEND_SCOPE = 'https://www.googleapis.com/auth/gmail.send'
READONLY_SCOPE = 'https://www.googleapis.com/auth/gmail.readonly'
SCOPES = (SEND_SCOPE, READONLY_SCOPE)
SCOPE_STRING = ' '.join(SCOPES)
AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
REVOKE_URL = 'https://oauth2.googleapis.com/revoke'
GMAIL_API = 'https://gmail.googleapis.com/gmail/v1/users/me'
TIMEOUT = 20
STATE_COOKIE = 'gmail_oauth'
PKCE_COOKIE = 'gmail_pkce'
STATUS_CONNECTED = 'connected'
STATUS_RECONNECT = 'reconnect_needed'
RESYNC_CAP = 200

_ACCESS = {}


class GmailAuthError(Exception):
    """Refresh token missing, revoked, or rejected by Google."""


def configured(settings):
    return bool(settings.get('GOOGLE_CLIENT_ID').strip() and settings.get('GOOGLE_CLIENT_SECRET').strip())


def is_connected(business):
    return bool(business and business['gmail_status'] == STATUS_CONNECTED and business['gmail_refresh_token_enc'])


def needs_reconnect(business):
    return bool(business and business['gmail_status'] == STATUS_RECONNECT)


def mailbox_ready(business):
    """True when this business may send: a live Gmail or Outlook grant, or SMTP if
    neither OAuth mailbox is in a broken state."""
    if is_connected(business) or outlook.is_connected(business):
        return True
    if needs_reconnect(business) or outlook.needs_reconnect(business):
        return False
    return bool(business['smtp_host'] and business['smtp_user'] and business['smtp_password_enc'])


def from_address(business):
    if is_connected(business) and (business['gmail_address'] or '').strip():
        return business['gmail_address'].strip()
    if outlook.is_connected(business) and outlook.from_address(business):
        return outlook.from_address(business)
    return (business['smtp_user'] or '').strip()


def redirect_uri(settings):
    return settings.base_url + '/app/settings/gmail/callback'


def _serializer(settings):
    return URLSafeTimedSerializer(settings.secret, salt='gmail-oauth')


def _pkce_challenge(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()


def http_request(method, url, **kwargs):
    kwargs.setdefault('timeout', TIMEOUT)
    with httpx.Client(timeout=kwargs.pop('timeout')) as client:
        return client.request(method, url, **kwargs)


def connect_url(settings, user_id, business_id):
    """Authorization URL plus the cookie values that bind the callback to this owner."""
    if not configured(settings):
        raise HTTPException(503, 'Gmail connect is not configured')
    verifier, nonce = secrets.token_urlsafe(48), secrets.token_urlsafe(16)
    state = _serializer(settings).dumps({'u': user_id, 'b': business_id, 'n': nonce})
    query = urlencode({
        'client_id': settings.get('GOOGLE_CLIENT_ID'),
        'redirect_uri': redirect_uri(settings),
        'response_type': 'code',
        'scope': SCOPE_STRING,
        'access_type': 'offline',
        'prompt': 'consent',
        'include_granted_scopes': 'false',
        'state': nonce,
        'code_challenge': _pkce_challenge(verifier),
        'code_challenge_method': 'S256',
    })
    return AUTH_URL + '?' + query, state, verifier


def finish_connect(settings, user, code, state_param, state_cookie, verifier):
    if not configured(settings):
        raise HTTPException(503, 'Gmail connect is not configured')
    try:
        payload = _serializer(settings).loads(state_cookie or '', max_age=600)
    except BadSignature:
        raise HTTPException(400, 'Gmail connect expired. Try again.') from None
    if payload.get('u') != user['id'] or payload.get('b') != user['business_id']:
        raise HTTPException(403, 'Gmail connect does not match this account')
    if not secrets.compare_digest(str(payload.get('n') or ''), state_param or ''):
        raise HTTPException(400, 'Gmail connect expired. Try again.')
    if not code or not verifier:
        raise HTTPException(400, 'Gmail connect was cancelled')
    token = _exchange_code(settings, code, verifier)
    refresh = token.get('refresh_token')
    access = token.get('access_token')
    if not refresh or not access:
        raise HTTPException(400, 'Google did not return a refresh token. Remove Evorove from your Google Account permissions and try again.')
    profile = _gmail_json('GET', GMAIL_API + '/profile', access)
    address = (profile.get('emailAddress') or '').strip().lower()
    history_id = str(profile.get('historyId') or '')
    if not address or '@' not in address:
        raise HTTPException(400, 'Google did not return a mailbox address')
    _store_connection(settings, user['business_id'], address, refresh, history_id, access, token.get('expires_in'))
    return address


def disconnect(settings, business_id):
    with connect(settings.db_path) as db:
        row = db.execute('SELECT * FROM businesses WHERE id=?', (business_id,)).fetchone()
    if not row:
        return
    token = ''
    if row['gmail_refresh_token_enc']:
        try:
            token = decrypt_password(settings, row['gmail_refresh_token_enc'])
        except Exception:
            token = ''
    if token:
        try:
            http_request('POST', REVOKE_URL, data={'token': token},
                         headers={'Content-Type': 'application/x-www-form-urlencoded'})
        except Exception:
            pass
    _ACCESS.pop(business_id, None)
    with connect(settings.db_path) as db:
        db.execute(
            'UPDATE businesses SET gmail_address=NULL,gmail_refresh_token_enc=NULL,gmail_history_id=NULL,'
            'gmail_status=NULL,gmail_reconnect_notified_at=NULL,'
            'mailbox_first_sent_at=NULL,mailbox_generation=mailbox_generation+1 WHERE id=?',
            (business_id,))


def send_message(settings, business, message):
    """users.messages.send. Sets message._gmail_thread_id from the response."""
    access = _access_token(settings, business)
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode().rstrip('=')
    body = {'raw': raw}
    thread_id = getattr(message, '_gmail_thread_id', None)
    if thread_id:
        body['threadId'] = thread_id
    payload = _gmail_json('POST', GMAIL_API + '/messages/send', access, json=body, business=business, settings=settings)
    returned = payload.get('threadId')
    if returned:
        message._gmail_thread_id = returned
    return returned


def fetch_messages(settings, business, last_history_id):
    """New INBOX messages after last_history_id. First call only records the cursor.

    Returns (messages, newest_history_id) in the same spirit as imap_fetch:
    an empty first poll, incremental history.list after that, and a 7-day
    resync when Google answers 404 (historyId too old).
    """
    access = _access_token(settings, business)
    if last_history_id is None or last_history_id == '':
        profile = _gmail_json('GET', GMAIL_API + '/profile', access, business=business, settings=settings)
        return [], str(profile.get('historyId') or '')
    try:
        records, newest = _history_records(access, str(last_history_id), business=business, settings=settings)
    except GmailStaleHistory:
        return _resync_seven_days(access, business=business, settings=settings)
    seen, parsed = set(), []
    for record in records:
        for added in record.get('messagesAdded') or []:
            meta = added.get('message') or {}
            labels = set(meta.get('labelIds') or [])
            if labels & {'SENT', 'DRAFT', 'SPAM', 'TRASH'}:
                continue
            message_id = meta.get('id')
            if not message_id or message_id in seen:
                continue
            seen.add(message_id)
            item = _load_message(access, message_id, meta.get('threadId'), business=business, settings=settings)
            if item:
                parsed.append(item)
            if len(parsed) >= 50:
                return parsed, str(record.get('id') or newest)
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
        already = current['gmail_status'] == STATUS_RECONNECT and current['gmail_reconnect_notified_at']
        db.execute(
            "UPDATE businesses SET gmail_status=?,outreach_paused=1 WHERE id=?",
            (STATUS_RECONNECT, business_id))
        db.execute("INSERT INTO log(business_id,event,detail,created_at) VALUES (?,'gmail_reconnect_needed',?,?)",
                   (business_id, (current['gmail_address'] or '')[:200], now()))
        if already:
            return False
        owner = db.execute("SELECT email FROM users WHERE business_id=? AND role='owner' ORDER BY created_at,id LIMIT 1",
                           (business_id,)).fetchone()
        db.execute('UPDATE businesses SET gmail_reconnect_notified_at=? WHERE id=?', (now(), business_id))
    address = current['gmail_address'] or 'your Gmail account'
    if owner:
        subject = 'Reconnect Gmail for Evorove'
        body = (
            'Evorove can no longer send or read mail for %s.\n\n'
            'Outreach is paused. Open Settings and click Connect Gmail, then turn sending back on:\n%s\n'
        ) % (address, settings.base_url + '/app/settings')
        try:
            notify.system_email(settings, owner['email'], subject, body)
        except Exception:
            with connect(settings.db_path) as db:
                db.execute("INSERT INTO log(business_id,event,detail,created_at) VALUES (?,'gmail_reconnect_mail_failed','System SMTP delivery failed',?)",
                           (business_id, now()))
    return True


class GmailStaleHistory(Exception):
    pass


def _store_connection(settings, business_id, address, refresh, history_id, access, expires_in):
    encrypted = encrypt_password(settings, refresh)
    with connect(settings.db_path) as db:
        db.execute('BEGIN IMMEDIATE')
        previous = db.execute('SELECT mailbox_generation FROM businesses WHERE id=?', (business_id,)).fetchone()
        generation = (previous['mailbox_generation'] if previous else 0) + 1
        db.execute(
            'UPDATE businesses SET gmail_address=?,gmail_refresh_token_enc=?,gmail_history_id=?,'
            'gmail_status=?,gmail_reconnect_notified_at=NULL,mailbox_first_sent_at=NULL,mailbox_generation=? WHERE id=?',
            (address, encrypted, history_id or None, STATUS_CONNECTED, generation, business_id))
    _cache_access(business_id, access, expires_in)


def _exchange_code(settings, code, verifier):
    response = http_request(
        'POST', TOKEN_URL,
        data={
            'client_id': settings.get('GOOGLE_CLIENT_ID'),
            'client_secret': settings.get('GOOGLE_CLIENT_SECRET'),
            'code': code,
            'code_verifier': verifier,
            'grant_type': 'authorization_code',
            'redirect_uri': redirect_uri(settings),
        },
        headers={'Content-Type': 'application/x-www-form-urlencoded'})
    if response.status_code != 200:
        raise HTTPException(400, 'Google did not complete the connection')
    try:
        payload = response.json()
    except Exception:
        raise HTTPException(400, 'Google did not complete the connection') from None
    if not isinstance(payload, dict) or payload.get('error'):
        raise HTTPException(400, 'Google did not complete the connection')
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
    if not business.get('gmail_refresh_token_enc'):
        raise GmailAuthError('missing_refresh_token')
    try:
        refresh = decrypt_password(settings, business['gmail_refresh_token_enc'])
    except Exception as exc:
        raise GmailAuthError('refresh_token_unreadable') from exc
    response = http_request(
        'POST', TOKEN_URL,
        data={
            'client_id': settings.get('GOOGLE_CLIENT_ID'),
            'client_secret': settings.get('GOOGLE_CLIENT_SECRET'),
            'refresh_token': refresh,
            'grant_type': 'refresh_token',
        },
        headers={'Content-Type': 'application/x-www-form-urlencoded'})
    # Testing (External) refresh tokens expire in 7 days. Google answers 400
    # invalid_grant / "Token has been expired or revoked." — same as a revoke.
    if response.status_code in {400, 401, 403}:
        raise GmailAuthError('invalid_grant')
    if response.status_code != 200:
        raise GmailAuthError('token_refresh_failed')
    payload = response.json()
    if not isinstance(payload, dict) or payload.get('error') == 'invalid_grant' or not payload.get('access_token'):
        raise GmailAuthError('invalid_grant')
    _cache_access(business_id, payload['access_token'], payload.get('expires_in'))
    return payload['access_token']


def _gmail_json(method, url, access, *, json=None, params=None, business=None, settings=None):
    response = http_request(method, url, headers={'Authorization': 'Bearer ' + access}, json=json, params=params)
    if response.status_code in {401, 403} and business is not None and settings is not None:
        _ACCESS.pop(business['id'], None)
        access = _access_token(settings, business)
        response = http_request(method, url, headers={'Authorization': 'Bearer ' + access}, json=json, params=params)
    if response.status_code in {401, 403}:
        raise GmailAuthError('gmail_unauthorized')
    if response.status_code == 404 and 'history' in url:
        raise GmailStaleHistory()
    if response.status_code >= 400:
        raise RuntimeError('gmail_http_%s' % response.status_code)
    if not response.content:
        return {}
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError('gmail_bad_payload')
    return payload


def _history_records(access, start, *, business, settings):
    records, newest, page = [], start, None
    while True:
        params = {'startHistoryId': start, 'maxResults': 100, 'labelId': 'INBOX',
                  'historyTypes': 'messageAdded'}
        if page:
            params['pageToken'] = page
        payload = _gmail_json('GET', GMAIL_API + '/history', access, params=params,
                              business=business, settings=settings)
        records.extend(payload.get('history') or [])
        newest = str(payload.get('historyId') or newest)
        page = payload.get('nextPageToken')
        if not page:
            return records, newest


def _resync_seven_days(access, *, business, settings):
    ids, page = [], None
    while len(ids) < RESYNC_CAP:
        params = {'q': 'in:inbox newer_than:7d', 'maxResults': 100}
        if page:
            params['pageToken'] = page
        payload = _gmail_json('GET', GMAIL_API + '/messages', access, params=params,
                              business=business, settings=settings)
        for item in payload.get('messages') or []:
            if item.get('id'):
                ids.append((item['id'], item.get('threadId')))
            if len(ids) >= RESYNC_CAP:
                break
        page = payload.get('nextPageToken')
        if not page:
            break
    ids.reverse()
    parsed = []
    for message_id, thread_id in ids[:50]:
        item = _load_message(access, message_id, thread_id, business=business, settings=settings)
        if item:
            parsed.append(item)
    profile = _gmail_json('GET', GMAIL_API + '/profile', access, business=business, settings=settings)
    return parsed, str(profile.get('historyId') or '')


def _load_message(access, message_id, thread_id, *, business, settings):
    from . import outreach
    payload = _gmail_json('GET', GMAIL_API + '/messages/' + message_id, access,
                          params={'format': 'raw'}, business=business, settings=settings)
    raw_b64 = payload.get('raw') or ''
    if not raw_b64:
        return None
    padding = '=' * (-len(raw_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(raw_b64 + padding)
    except Exception:
        return None
    labels = set(payload.get('labelIds') or [])
    if labels & {'SENT', 'DRAFT', 'SPAM', 'TRASH'}:
        return None
    parsed = outreach.parse_email(message_id, raw)
    parsed['gmail_thread_id'] = payload.get('threadId') or thread_id
    parsed['gmail_id'] = payload.get('id') or message_id
    return parsed
