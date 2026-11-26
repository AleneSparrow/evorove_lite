"""Public website chat. One key, one visitor thread, the same sales brain as email."""
import hashlib
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from uuid import uuid4

from itsdangerous import BadSignature, URLSafeTimedSerializer

from . import billing, calendar, chat, notify, outreach
from .db import connect, now

SALT = 'evorove:widget:v1'
TOKEN_MAX_AGE = 30 * 24 * 60 * 60
PERSON_GAP = timedelta(seconds=5)
PERSON_HOUR = 30
IP_HOUR = 60
KEY_HOUR = 120
TEXT_MAX = 2000
DEFAULT_ACCENT = '#ff4d1a'
SOURCE = 'website-chat'
CLOSED = "Understood. I'll leave it there."
WAIT = 'Please wait a moment before sending another message.'
LENGTH = 'Write a message between 1 and 2000 characters.'
PAUSED = chat.PAUSED
UNAVAILABLE = 'unavailable'
EMAIL_RE = re.compile(r'\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,24}\b', re.I)
_NAME_SKIP = frozenset({
    'i', 'im', "i'm", 'am', 'my', 'name', 'is', 'email', 'me', 'this', 'hi', 'hello', 'hey',
    'please', 'thanks', 'thank', 'you', 'the', 'a', 'an', 'and', 'its', "it's",
})
_INTRO_RE = re.compile(r"\b(i'm|i am|my name is)\b", re.I)
ACCENT_RE = re.compile(r'^#[0-9A-Fa-f]{6}$')
HOST_RE = re.compile(r'^[A-Za-z0-9.-]+(?::\d{1,5})?$')


def ai_ready(settings, business_id):
    return chat.ai_ready(settings, business_id)


def reply_fn(business, person, message_row, *, settings=None, business_id=None):
    """Same brain as the signed chat page. Tests may replace this function."""
    return chat.reply_fn(business, person, message_row, settings=settings,
                         business_id=business_id or business["id"])


def snippet(settings, key):
    return '<script src="' + settings.base_url.rstrip('/') + '/widget.js" data-key="' + key + '" async></script>'


def new_key():
    return 'pk_' + secrets.token_urlsafe(24)


def ensure_key(settings, business_id):
    with connect(settings.db_path) as db:
        row = db.execute('SELECT widget_key FROM businesses WHERE id=?', (business_id,)).fetchone()
        if row and row[0]:
            return row[0]
        for _ in range(5):
            key = new_key()
            try:
                db.execute('UPDATE businesses SET widget_key=? WHERE id=?', (key, business_id))
                return key
            except sqlite3.IntegrityError:
                continue
    raise RuntimeError('Could not issue a widget key')


def reissue_key(settings, business_id):
    with connect(settings.db_path) as db:
        for _ in range(5):
            key = new_key()
            try:
                db.execute('UPDATE businesses SET widget_key=? WHERE id=?', (key, business_id))
                return key
            except sqlite3.IntegrityError:
                continue
    raise RuntimeError('Could not reissue a widget key')


def parse_sites(text):
    hosts = []
    seen = set()
    for line in (text or '').replace(',', '\n').splitlines():
        raw = line.strip()
        if not raw:
            continue
        parsed = urlparse(raw if '://' in raw else 'https://' + raw)
        host = (parsed.hostname or '').lower()
        if not host or not HOST_RE.match(host if not parsed.port else host + ':' + str(parsed.port)):
            continue
        label = host if not parsed.port or parsed.port in (80, 443) else host + ':' + str(parsed.port)
        if label not in seen:
            seen.add(label)
            hosts.append(label)
    return hosts


def sites_text(text):
    return '\n'.join(parse_sites(text))


def accent_value(value):
    text = (value or '').strip()
    return text.lower() if ACCENT_RE.match(text) else DEFAULT_ACCENT


def request_origin(origin, referer=''):
    """Same-origin XHR may omit Origin; fall back to Referer so the demo page works."""
    if origin and origin != 'null':
        return origin.rstrip('/')
    parsed = urlparse(referer or '')
    if parsed.scheme in {'http', 'https'} and parsed.netloc:
        return parsed.scheme + '://' + parsed.netloc
    return ''


def origin_host(origin):
    if not origin or origin == 'null':
        return None
    parsed = urlparse(origin)
    host = (parsed.hostname or '').lower()
    if not host:
        return None
    if parsed.port and parsed.port not in (80, 443):
        return host + ':' + str(parsed.port)
    return host


def origin_allowed(business, origin):
    host = origin_host(origin)
    allowed = set(parse_sites(business.get('widget_sites') if business else ''))
    if not host or not allowed:
        return False
    candidates = {host}
    name = host.split(':', 1)[0]
    candidates.add(name)
    if name.startswith('www.') and len(name) > 4:
        candidates.add(name[4:])
        if ':' in host:
            candidates.add(name[4:] + ':' + host.split(':', 1)[1])
    else:
        candidates.add('www.' + name)
        if ':' in host:
            candidates.add('www.' + host)
    return bool(candidates & allowed)


def by_key(settings, key):
    key = (key or '').strip()
    if not key:
        return None
    with connect(settings.db_path) as db:
        row = db.execute('SELECT * FROM businesses WHERE widget_key=?', (key,)).fetchone()
    return dict(row) if row else None


def _token(settings, business_id, person_id):
    return URLSafeTimedSerializer(settings.secret, salt=SALT).dumps(
        {'business_id': business_id, 'person_id': person_id})


def _person_from_token(settings, business_id, token):
    try:
        data = URLSafeTimedSerializer(settings.secret, salt=SALT).loads(token or '', max_age=TOKEN_MAX_AGE)
    except (BadSignature, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get('business_id') != business_id or not isinstance(data.get('person_id'), str):
        return None
    with connect(settings.db_path) as db:
        row = db.execute('SELECT * FROM people WHERE id=? AND business_id=?',
                         (data['person_id'], business_id)).fetchone()
    return dict(row) if row else None


def _email_in(text):
    for match in EMAIL_RE.findall(text or ''):
        value = match.lower()
        if value.endswith('.invalid') or len(value) > 254:
            continue
        return value
    return None


def _name_tokens(text):
    cleaned = re.sub(r"[^A-Za-z\s'.-]", ' ', text or '')
    tokens = []
    for raw in cleaned.split():
        word = raw.strip(".'-")
        if not word or len(word) < 2 or word.lower() in _NAME_SKIP:
            continue
        tokens.append(word[:40])
        if len(tokens) == 4:
            break
    return ' '.join(tokens)[:120] if tokens else None


def _visitor_name(text, fields=None):
    """A name the visitor actually gave, not a sentence from the chat."""
    given = str((fields or {}).get('name') or '').strip()
    if given and '@' not in given:
        parsed = _name_tokens(given)
        if parsed:
            return parsed
    if not _email_in(text or '') and not _INTRO_RE.search(text or ''):
        return None
    return _name_tokens(EMAIL_RE.sub(' ', text or ''))


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _rate_hit(settings, ip, key):
    stamp = int(time.time())
    limited = False
    with connect(settings.db_path) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM rate_limits WHERE window_start < ?', (stamp - 3600,))
        for label, cap in (('ip:' + (ip or 'unknown'), IP_HOUR), ('key:' + (key or ''), KEY_HOUR)):
            slot = _digest('widget:' + label)
            db.execute('INSERT INTO rate_limits VALUES (?,1,?) ON CONFLICT(key) DO UPDATE SET attempts=attempts+1',
                       (slot, stamp))
            limited |= db.execute('SELECT attempts FROM rate_limits WHERE key=?', (slot,)).fetchone()[0] > cap
    return limited


def _person_limited(settings, business_id, person_id):
    moment = datetime.now(timezone.utc)
    hour = (moment - timedelta(hours=1)).isoformat()
    with connect(settings.db_path) as db:
        last = db.execute(
            "SELECT created_at FROM messages WHERE person_id=? AND direction='in' AND channel='chat' "
            'ORDER BY created_at DESC LIMIT 1', (person_id,)).fetchone()
        if last:
            seen = datetime.fromisoformat(last[0])
            if seen.tzinfo is None:
                seen = seen.replace(tzinfo=timezone.utc)
            if moment - seen < PERSON_GAP:
                return True
        count = db.execute(
            "SELECT COUNT(*) FROM messages WHERE person_id=? AND direction='in' AND channel='chat' AND created_at>=?",
            (person_id, hour)).fetchone()[0]
    return count >= PERSON_HOUR


def _messages(settings, person_id):
    with connect(settings.db_path) as db:
        rows = db.execute(
            'SELECT direction, body FROM messages WHERE person_id=? ORDER BY created_at, id',
            (person_id,)).fetchall()
    return [{'direction': row['direction'], 'body': row['body']} for row in rows]


def _payment_url(business, person):
    link = billing.payment_link_for(business, person['id'])
    if not str(link).startswith('https://'):
        return None
    return link


def _payload(settings, business, person, token, notice='', closed=False, payment_url=None):
    offered = False
    with connect(settings.db_path) as db:
        offered = bool(db.execute(
            "SELECT 1 FROM messages WHERE person_id=? AND direction='out' AND lower(COALESCE(move,''))='offer'",
            (person['id'],)).fetchone())
    pay = _payment_url(business, person) if offered else None
    if payment_url:
        pay = payment_url
    return {
        'ok': True, 'visitor': token, 'messages': _messages(settings, person['id']),
        'notice': notice, 'closed': closed or person['stage'] in {'done', 'lost'},
        'payment_url': pay, 'booking': calendar.connected(business),
        'sender': (business['sender_name'] or business['name'] or 'Chat').strip() or 'Chat',
        'accent': business.get('widget_accent') or DEFAULT_ACCENT,
    }


def _insert(db, person_id, direction, body, move):
    message_id = str(uuid4())
    stamp = now()
    db.execute(
        'INSERT INTO messages (id,person_id,direction,body,move,created_at,channel,reply_processed) '
        'VALUES (?,?,?,?,?,?,?,?)',
        (message_id, person_id, direction, body, move, stamp, 'chat', 1))
    return {'id': message_id, 'person_id': person_id, 'direction': direction, 'body': body,
            'move': move, 'created_at': stamp, 'channel': 'chat', 'reply_processed': 1}


def _create_person(db, business_id, text, email):
    person_id = str(uuid4())
    stamp = now()
    address = email or ('chat-' + person_id + '@visitor.invalid')
    pain = ' '.join(text.split())[:500] or 'Website chat visitor'
    db.execute(
        'INSERT INTO people(id,business_id,name,email,pain,evidence_quote,source_url,stage,created_at,updated_at) '
        "VALUES (?,?,?,?,?,?,'website-chat','in_progress',?,?)",
        (person_id, business_id, 'Website visitor', address, pain, pain, stamp, stamp))
    return dict(db.execute('SELECT * FROM people WHERE id=?', (person_id,)).fetchone())


def _attach_email(db, business_id, person, email):
    if not email or email.endswith('.invalid'):
        return person
    current = (person.get('email') or '')
    if current.lower() == email:
        return person
    if not current.endswith('.invalid'):
        return person
    try:
        db.execute('UPDATE people SET email=?,updated_at=? WHERE id=? AND business_id=?',
                   (email, now(), person['id'], business_id))
    except sqlite3.IntegrityError:
        return person
    row = db.execute('SELECT * FROM people WHERE id=?', (person['id'],)).fetchone()
    return dict(row) if row else person


def _attach_name(db, business_id, person, name):
    if not name:
        return person
    current = (person.get('name') or '').strip()
    if current and current != 'Website visitor':
        return person
    db.execute('UPDATE people SET name=?,updated_at=? WHERE id=? AND business_id=?',
               (name[:120], now(), person['id'], business_id))
    row = db.execute('SELECT * FROM people WHERE id=?', (person['id'],)).fetchone()
    return dict(row) if row else person


def _gate(settings, origin, key):
    if not origin:
        return None
    business = by_key(settings, key)
    if not business or not origin_allowed(business, origin) or not int(business.get('widget_enabled') or 0):
        return None
    return business


def config(settings, origin, key):
    business = _gate(settings, origin, key)
    if not business:
        return 403, {'ok': False, 'error': UNAVAILABLE}, None
    return 200, {
        'ok': True,
        'accent': business.get('widget_accent') or DEFAULT_ACCENT,
        'sender': (business['sender_name'] or business['name'] or 'Chat').strip() or 'Chat',
        'booking': calendar.connected(business),
    }, business


def accept(settings, origin, ip, fields):
    key = str(fields.get('key') or '').strip()
    business = _gate(settings, origin, key)
    if not business:
        return 403, {'ok': False, 'error': UNAVAILABLE}, None
    text = str(fields.get('text') or '').strip()
    if not 1 <= len(text) <= TEXT_MAX:
        return 400, {'ok': False, 'error': 'length', 'notice': LENGTH}, business
    if _rate_hit(settings, ip, key):
        return 429, {'ok': False, 'error': 'wait', 'notice': WAIT}, business
    email = _email_in(str(fields.get('email') or '')) or _email_in(text)
    name = _visitor_name(text, fields)
    created = False
    person = _person_from_token(settings, business['id'], str(fields.get('visitor') or ''))
    with connect(settings.db_path) as db:
        if person:
            person = _attach_email(db, business['id'], person, email)
            person = _attach_name(db, business['id'], person, name)
        else:
            person = _create_person(db, business['id'], text, email)
            person = _attach_name(db, business['id'], person, name)
            created = True
    token = _token(settings, business['id'], person['id'])
    if person['stage'] in {'done', 'lost'}:
        return 200, _payload(settings, business, person, token, closed=True), business
    if created:
        notify.new_chat(settings, business, person)
    if _person_limited(settings, business['id'], person['id']):
        return 429, {**_payload(settings, business, person, token, WAIT), 'ok': False, 'error': 'wait'}, business
    hostile = outreach.HOSTILE.search(text[:500])
    if outreach.is_opt_out(text) or hostile:
        with connect(settings.db_path) as db:
            _insert(db, person['id'], 'in', text, None)
        reason = 'chat_hostile' if hostile and not outreach.is_opt_out(text) else 'chat_opt_out'
        outreach.stop_contact(settings, business['id'], person, reason)
        with connect(settings.db_path) as db:
            person = dict(db.execute('SELECT * FROM people WHERE id=?', (person['id'],)).fetchone())
        return 200, _payload(settings, business, person, token, CLOSED, closed=True), business
    with connect(settings.db_path) as db:
        inbound = _insert(db, person['id'], 'in', text, None)
    status, move, body = chat.generate(settings, business, person, inbound, reply=reply_fn)
    if status == 'pause':
        return 200, _payload(settings, business, person, token, PAUSED), business
    if status in {'fail', 'unready'}:
        with connect(settings.db_path) as db:
            db.execute('UPDATE messages SET reply_processed=0 WHERE id=?', (inbound['id'],))
        if status == 'fail':
            notify.chat_reply_failed(settings, business, person)
        return 200, _payload(settings, business, person, token, PAUSED), business
    label = str(move or '').strip()[:64] or None
    payment_url = None
    stage = 'offer_made' if move == outreach.OFFER else None
    with connect(settings.db_path) as db:
        _insert(db, person['id'], 'out', body, label)
        if stage:
            db.execute('UPDATE people SET stage=?,last_move=?,updated_at=? WHERE id=?',
                       (stage, label, now(), person['id']))
        else:
            db.execute('UPDATE people SET last_move=?,updated_at=? WHERE id=?', (label, now(), person['id']))
    if move == outreach.END_CONTACT:
        outreach.stop_contact(settings, business['id'], person, 'chat_hostile')
    if move == outreach.OFFER:
        payment_url = _payment_url(business, person)
    with connect(settings.db_path) as db:
        person = dict(db.execute('SELECT * FROM people WHERE id=?', (person['id'],)).fetchone())
    return 200, _payload(settings, business, person, token, payment_url=payment_url), business


def cors_origin(business, origin):
    if business and origin_allowed(business, origin):
        return origin.rstrip('/')
    return None
