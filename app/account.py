"""The /account page (2026-12 redesign): the owner's own profile and photo,
sign-in methods (moved here from Settings), two-step sign-in by SMS (only
once TWILIO_ACCOUNT_SID/TWILIO_AUTH_TOKEN/TWILIO_FROM are set -- see app/sms.py),
privacy controls, data export and account deletion.
"""
import csv
import io
import json
import os
import re
import smtplib
import ssl
import zipfile
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4
import secrets

from argon2.exceptions import VerificationError, InvalidHashError
from fastapi import HTTPException

from . import auth
from .db import connect, now

PHOTO_SIZE = 256
PHOTO_TYPES = {'image/png', 'image/jpeg', 'image/webp'}
PHOTO_MAX_BYTES = 8_000_000


def photo_dir(settings):
    path = Path(settings.db_path).resolve().parent / 'photos'
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def save_photo(settings, user_id, content_type, data):
    if content_type not in PHOTO_TYPES:
        raise HTTPException(400, 'Use a PNG, JPEG or WebP image')
    if not data or len(data) > PHOTO_MAX_BYTES:
        raise HTTPException(400, 'Image must be 8 MB or less')
    from PIL import Image, UnidentifiedImageError
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except (UnidentifiedImageError, OSError):
        raise HTTPException(400, 'Could not read that image') from None
    image = image.convert('RGB')
    image.thumbnail((PHOTO_SIZE, PHOTO_SIZE))
    path = photo_dir(settings) / f'{user_id}.jpg'
    image.save(path, 'JPEG', quality=85)
    with connect(settings.db_path) as db:
        db.execute('UPDATE users SET photo_path=? WHERE id=?', (str(path), user_id))


def update_profile(settings, user_id, display_name, timezone_name):
    display_name = ' '.join((display_name or '').split())[:120]
    timezone_name = (timezone_name or '').strip()[:64]
    if timezone_name:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(400, 'Enter a valid time zone, e.g. America/New_York') from None
    with connect(settings.db_path) as db:
        db.execute('UPDATE users SET display_name=?, timezone=? WHERE id=?',
                   (display_name or None, timezone_name or None, user_id))


def set_product_news(settings, user_id, enabled):
    with connect(settings.db_path) as db:
        db.execute('UPDATE users SET product_news_opt_in=? WHERE id=?', (1 if enabled else 0, user_id))


PHONE_RE = re.compile(r'^[0-9+().\-\s]{5,40}$')


def request_2fa_enable(settings, user_id, phone):
    """Text a code to the phone number, ready for confirm_2fa_enable."""
    from . import sms
    phone = (phone or '').strip()
    if not PHONE_RE.match(phone):
        raise HTTPException(400, 'Enter a valid phone number')
    twilio = sms.provider(settings)
    if not twilio:
        raise HTTPException(503, 'Two-step sign-in is coming soon')
    with connect(settings.db_path) as db:
        code_id, code = sms.issue_code(db, user_id, phone, 'enable')
    twilio.send_code(phone, code)
    return code_id


def confirm_2fa_enable(settings, user_id, code_id, code):
    """True and the phone now saved + two-step turned on, or False on a bad code."""
    from . import sms
    with connect(settings.db_path) as db:
        if not sms.verify_code(db, code_id, user_id, code):
            return False
        phone = sms.code_phone(db, code_id, user_id)
        db.execute('UPDATE users SET twofa_enabled=1, phone=? WHERE id=?', (phone, user_id))
    return True


def disable_2fa(settings, user_id):
    with connect(settings.db_path) as db:
        db.execute('UPDATE users SET twofa_enabled=0 WHERE id=?', (user_id,))
        db.execute('DELETE FROM trusted_devices WHERE user_id=?', (user_id,))


def change_password(settings, user, current_password, new_password):
    if not auth.has_password(user):
        raise HTTPException(400, 'This account signs in with Google or Microsoft')
    try:
        valid = auth.HASHER.verify(user['password_hash'], current_password)
    except (VerificationError, InvalidHashError):
        valid = False
    if not valid:
        raise HTTPException(400, 'Current password is incorrect')
    auth.password_rule(new_password)
    hashed = auth.HASHER.hash(new_password)
    with connect(settings.db_path) as db:
        db.execute('UPDATE users SET password_hash=? WHERE id=?', (hashed, user['id']))


def set_first_password(settings, user, new_password):
    """An account that has only ever signed in via Google/Microsoft sets a password
    for the first time -- no current password to check."""
    if auth.has_password(user):
        raise HTTPException(400, 'Use Change password instead')
    auth.password_rule(new_password)
    hashed = auth.HASHER.hash(new_password)
    with connect(settings.db_path) as db:
        db.execute('UPDATE users SET password_hash=? WHERE id=?', (hashed, user['id']))


def _send_system_email(settings, recipient, subject, body):
    host = settings.get('SYSTEM_SMTP_HOST')
    message = EmailMessage()
    message['From'] = settings.get('SYSTEM_SMTP_FROM', 'dev@localhost')
    message['To'] = recipient
    message['Subject'] = subject
    message.set_content(body)
    if not host:
        if urlparse(settings.base_url).hostname not in {'localhost', '127.0.0.1'}:
            raise RuntimeError('System SMTP is not configured')
        mailbox = Path('.local/mailbox')
        mailbox.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = mailbox / (str(uuid4()) + '.eml')
        with open(path, 'x', opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
            file.write(message.as_string())
        return
    with smtplib.SMTP(host, int(settings.get('SYSTEM_SMTP_PORT', '587')), timeout=15) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        if settings.get('SYSTEM_SMTP_USER'):
            smtp.login(settings.get('SYSTEM_SMTP_USER'), settings.get('SYSTEM_SMTP_PASSWORD'))
        smtp.send_message(message)


def _email_in_use(db, email):
    return bool(db.execute('SELECT 1 FROM users WHERE email=?', (email,)).fetchone()
                or db.execute('SELECT 1 FROM user_emails WHERE email=?', (email,)).fetchone())


def request_email_change(settings, user_id, new_email, kind):
    """kind is 'change' (replaces the primary sign-in email) or 'add' (a second
    sign-in email). Either way nothing changes until the link is followed."""
    new_email = auth.email_address(new_email)
    with connect(settings.db_path) as db:
        if _email_in_use(db, new_email):
            raise HTTPException(400, 'That email is already in use')
    token = secrets.token_urlsafe(32)
    with connect(settings.db_path) as db:
        db.execute('INSERT INTO email_changes VALUES (?,?,?,?,?,0)',
                   (auth.digest(token), user_id, new_email, kind,
                    (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()))
    link = f'{settings.base_url}/account/confirm-email?token={token}'
    verb = 'added as a second sign-in email for' if kind == 'add' else 'become the sign-in email for'
    try:
        _send_system_email(settings, new_email, 'Confirm your Evorove email',
                           f'Confirm this address within 30 minutes to have it {verb} your Evorove account:\n{link}\n')
    except Exception:
        with connect(settings.db_path) as db:
            db.execute('UPDATE email_changes SET used=1 WHERE token_hash=?', (auth.digest(token),))
        raise HTTPException(500, 'Could not send the confirmation email. Try again.') from None


def confirm_email_change(settings, token):
    with connect(settings.db_path) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM email_changes WHERE token_hash=? AND used=0 AND expires_at>?',
                         (auth.digest(token), now())).fetchone()
        if not row:
            raise HTTPException(400, 'Invalid or expired confirmation link')
        db.execute('UPDATE email_changes SET used=1 WHERE token_hash=?', (auth.digest(token),))
        if _email_in_use(db, row['new_email']):
            raise HTTPException(400, 'That email is already in use')
        if row['kind'] == 'add':
            db.execute('INSERT INTO user_emails(id,user_id,email,created_at) VALUES (?,?,?,?)',
                       (str(uuid4()), row['user_id'], row['new_email'], now()))
        else:
            db.execute('UPDATE users SET email=? WHERE id=?', (row['new_email'], row['user_id']))
    return row['kind']


def secondary_emails(settings, user_id):
    with connect(settings.db_path) as db:
        return [dict(row) for row in db.execute(
            'SELECT * FROM user_emails WHERE user_id=? ORDER BY created_at', (user_id,))]


def remove_secondary_email(settings, user_id, email_id):
    with connect(settings.db_path) as db:
        db.execute('DELETE FROM user_emails WHERE id=? AND user_id=?', (email_id, user_id))


def export_data(settings, business_id):
    """contacts.csv, conversations.json, settings.json -- everything this
    client's account holds, for Download my data."""
    with connect(settings.db_path) as db:
        biz = dict(db.execute('SELECT * FROM businesses WHERE id=?', (business_id,)).fetchone())
        people = [dict(row) for row in db.execute('SELECT * FROM people WHERE business_id=?', (business_id,)).fetchall()]
        messages = [dict(row) for row in db.execute(
            "SELECT m.* FROM messages m JOIN people p ON p.id=m.person_id WHERE p.business_id=? ORDER BY m.created_at",
            (business_id,)).fetchall()]
    biz = {key: value for key, value in biz.items() if not key.endswith('_enc')}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
        contacts_csv = io.StringIO()
        if people:
            writer = csv.DictWriter(contacts_csv, fieldnames=list(people[0].keys()))
            writer.writeheader()
            writer.writerows(people)
        zf.writestr('contacts.csv', contacts_csv.getvalue())
        zf.writestr('conversations.json', json.dumps(messages, indent=2, default=str))
        zf.writestr('settings.json', json.dumps(biz, indent=2, default=str))
    return buffer.getvalue()


# --- account deletion --------------------------------------------------------------
# Deletion order respects every foreign key in migrations/*.sql: leaves first,
# businesses/users last. domain_stoplist/keyword_hints/naics_keywords/
# legacy_business_map besides domain_stoplist are shared catalogs, never touched;
# domain_stoplist itself IS per-business data and is deleted with the rest.

_PERSON_SCOPED_TABLES = ('meetings', 'calendar_book_links', 'calendar_offers', 'follow_ups', 'missing_facts')
_BUSINESS_SCOPED_TABLES = ('payments', 'company_facts', 'materials', 'provider_keys', 'billing_events',
                          'runs', 'suppressions', 'trial_claims', 'mailbox_sends', 'domain_stoplist', 'log')
_USER_SCOPED_TABLES = ('auth_identities', 'sessions', 'password_resets', 'user_emails', 'email_changes')


def delete_account(settings, user_id, business_id):
    """Irreversible: deletes this one client's business and every row that
    belongs to it, and the signing-in user. Never called for anyone but the
    account holder, and only after they confirm by typing DELETE."""
    with connect(settings.db_path) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM messages WHERE person_id IN (SELECT id FROM people WHERE business_id=?)', (business_id,))
        for table in _PERSON_SCOPED_TABLES:
            db.execute(f'DELETE FROM {table} WHERE business_id=?', (business_id,))
        material_paths = [row[0] for row in db.execute(
            "SELECT path FROM materials WHERE business_id=? AND kind='file' AND path IS NOT NULL", (business_id,))]
        for table in _BUSINESS_SCOPED_TABLES:
            db.execute(f'DELETE FROM {table} WHERE business_id=?', (business_id,))
        db.execute('DELETE FROM people WHERE business_id=?', (business_id,))
        for table in _USER_SCOPED_TABLES:
            db.execute(f'DELETE FROM {table} WHERE user_id=?', (user_id,))
        db.execute('DELETE FROM users WHERE id=?', (user_id,))
        db.execute('DELETE FROM businesses WHERE id=?', (business_id,))
    photo = photo_dir(settings) / f'{user_id}.jpg'
    photo.unlink(missing_ok=True)
    for path in material_paths:
        Path(path).unlink(missing_ok=True)
