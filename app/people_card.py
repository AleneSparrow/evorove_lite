"""Save only the contact details a person actually wrote down."""
import json
import re
import sqlite3

from . import llm as llm_api
from .db import connect, now
from .keys import available

EMAIL_RE = re.compile(r'\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,24}\b', re.I)
PHONE_RE = re.compile(r'(?:\+|00)?\d[\d\s().-]{6,}\d')
FIELDS = ('name', 'email', 'phone', 'preferred_contact', 'contact_value')
SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': list(FIELDS),
    'properties': {name: {'type': 'string'} for name in FIELDS},
}
PROMPT = (
    'Extract contact details the person stated in this message. Copy their words. '
    'Leave a field as an empty string when they did not state it. Do not guess or complete anything. '
    'name is their personal name. email is the mailbox they wrote. phone is the telephone number they wrote. '
    'preferred_contact is the channel they named, such as WhatsApp, Telegram, Instagram, or phone. '
    'contact_value is the handle, number, or phrase they gave for how to reach them, copied from the message. '
    'A convenient time they mention belongs in contact_value only when they gave no separate handle.'
)


def real_email(value):
    """A mailbox we can put on an invitation. Placeholders are not mailboxes."""
    email = (value or '').strip().lower()
    if '@' not in email or email.endswith('.invalid') or any(ch.isspace() for ch in email):
        return None
    local, _, domain = email.partition('@')
    if not local or '.' not in domain or '..' in email:
        return None
    return email


def placeholder_email(person_id):
    """Unique, not an address, and never shown or sent."""
    return 'id:' + person_id


def shown_email(value):
    return real_email(value) or ''


def capture(settings, business, person, text, *, llm=None):
    """Read one inbound message and fill only the fields the person stated."""
    source = text or ''
    found = _literal(source)
    for key, value in _from_model(settings, business, person, source, llm=llm).items():
        if value:
            found[key] = value
    grounded = {key: value for key, value in found.items() if _grounded(source, key, value)}
    if not grounded:
        return person
    return _apply(settings, business['id'], person, grounded) or person


def _literal(text):
    found = {}
    email = None
    for match in EMAIL_RE.findall(text or ''):
        if real_email(match):
            email = real_email(match)
            break
    if email:
        found['email'] = email
    phone = PHONE_RE.search(text or '')
    if phone and len(re.sub(r'\D', '', phone.group(0))) >= 7:
        found['phone'] = ' '.join(phone.group(0).split())
    return found


def _from_model(settings, business, person, text, *, llm=None):
    if not text or not (llm is not None or available(settings, business['id'])):
        return {}
    try:
        answer = (llm or llm_api.ask)(
            PROMPT, json.dumps({'MESSAGE': text[:2000], 'KNOWN_NAME': person.get('name') or ''}, ensure_ascii=False),
            schema=SCHEMA, purpose='contact_extract', business_id=business['id'])
    except Exception:
        return {}
    if not isinstance(answer, dict):
        return {}
    return {key: ' '.join(str(answer.get(key) or '').split())[:200] for key in FIELDS}


def _grounded(text, key, value):
    raw = (value or '').strip()
    if not raw or raw.lower() in {'website visitor', 'unknown', 'n/a', 'none'}:
        return False
    haystack = text or ''
    folded = haystack.casefold()
    if key == 'email':
        return real_email(raw) is not None and raw.casefold() in folded
    if key == 'phone':
        digits = re.sub(r'\D', '', raw)
        return len(digits) >= 7 and digits in re.sub(r'\D', '', haystack)
    if key == 'name':
        tokens = [part for part in re.split(r"[^A-Za-z'-]+", raw) if len(part) >= 2]
        return bool(tokens) and all(part.casefold() in folded for part in tokens)
    return len(raw) <= 200 and raw.casefold() in folded


def _apply(settings, business_id, person, found):
    current_email = real_email(person.get('email'))
    email = real_email(found.get('email'))
    assignments = []
    if email and email != current_email:
        assignments.append(('email=?', email))
    name = (found.get('name') or '').strip()
    current_name = (person.get('name') or '').strip()
    if name and name.casefold() != current_name.casefold():
        if current_name in {'', 'Website visitor'} or len(name.split()) >= len(current_name.split()):
            assignments.append(('name=?', name[:120]))
    for key in ('phone', 'preferred_contact', 'contact_value'):
        value = (found.get(key) or '').strip()
        current = (person.get(key) or '').strip()
        if value and value.casefold() != current.casefold():
            assignments.append((key + '=?', value[:200]))
    if not assignments:
        return person
    assignments.append(('updated_at=?', now()))
    where = (person['id'], business_id)
    with connect(settings.db_path) as db:
        try:
            _write(db, assignments, where)
        except sqlite3.IntegrityError:
            kept = [item for item in assignments if item[0] != 'email=?']
            if not any(item[0] != 'updated_at=?' for item in kept):
                return person
            _write(db, kept, where)
        row = db.execute('SELECT * FROM people WHERE id=?', (person['id'],)).fetchone()
    return dict(row) if row else person


def _write(db, assignments, where):
    db.execute(
        'UPDATE people SET ' + ','.join(sql for sql, _ in assignments) + ' WHERE id=? AND business_id=?',
        [value for _, value in assignments] + list(where))
