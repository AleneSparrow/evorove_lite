"""One-time SMS codes for two-step sign-in: a small provider interface plus a
Twilio implementation. Two-step sign-in is only ever offered when
TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and TWILIO_FROM are all set in the
environment -- Evorove never creates or requests Twilio keys itself.
"""
import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import httpx

CODE_TTL = timedelta(minutes=10)
MAX_ATTEMPTS = 5
TWILIO_API = 'https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json'
DEVICE_COOKIE = 'evorove_device'
DEVICE_MAX_AGE = 60 * 60 * 24 * 180  # 180 days


def configured(settings):
    return bool(settings.get('TWILIO_ACCOUNT_SID').strip() and settings.get('TWILIO_AUTH_TOKEN').strip()
                and settings.get('TWILIO_FROM').strip())


class TwilioSms:
    """Sends one text per code through the Twilio Messages API."""

    def __init__(self, settings, client=None):
        self.settings = settings
        self.client = client or httpx.Client(timeout=20)

    def send_code(self, to_phone, code):
        sid = self.settings.get('TWILIO_ACCOUNT_SID')
        response = self.client.post(
            TWILIO_API.format(sid=sid),
            auth=(sid, self.settings.get('TWILIO_AUTH_TOKEN')),
            data={'From': self.settings.get('TWILIO_FROM'), 'To': to_phone,
                  'Body': f'Your Evorove code is {code}'})
        response.raise_for_status()
        return response


def provider(settings, client=None):
    return TwilioSms(settings, client=client) if configured(settings) else None


def _code_hash(code):
    return hashlib.sha256((code or '').encode()).hexdigest()


def generate_code():
    return '%06d' % secrets.randbelow(1_000_000)


def issue_code(db, user_id, phone, purpose, now=None):
    now = now or datetime.now(timezone.utc)
    code = generate_code()
    code_id = str(uuid.uuid4())
    db.execute(
        'INSERT INTO twofa_codes (id,user_id,code_hash,purpose,phone,expires_at,attempts,used,created_at) '
        'VALUES (?,?,?,?,?,?,0,0,?)',
        (code_id, user_id, _code_hash(code), purpose, phone, (now + CODE_TTL).isoformat(), now.isoformat()))
    db.commit()
    return code_id, code


def verify_code(db, code_id, user_id, code, now=None):
    """True if the code matches, is unused, unexpired, and under the attempt cap."""
    now = now or datetime.now(timezone.utc)
    row = db.execute('SELECT * FROM twofa_codes WHERE id=? AND user_id=?', (code_id, user_id)).fetchone()
    if not row or row['used'] or row['attempts'] >= MAX_ATTEMPTS:
        return False
    if datetime.fromisoformat(row['expires_at']) < now:
        return False
    db.execute('UPDATE twofa_codes SET attempts=attempts+1 WHERE id=?', (code_id,))
    db.commit()
    if not secrets.compare_digest(row['code_hash'], _code_hash(code)):
        return False
    db.execute('UPDATE twofa_codes SET used=1 WHERE id=?', (code_id,))
    db.commit()
    return True


def code_phone(db, code_id, user_id):
    row = db.execute('SELECT phone FROM twofa_codes WHERE id=? AND user_id=?', (code_id, user_id)).fetchone()
    return row['phone'] if row else None


def device_hash(device_token):
    return hashlib.sha256((device_token or '').encode()).hexdigest()


def is_trusted_device(db, user_id, device_token):
    if not device_token:
        return False
    row = db.execute('SELECT 1 FROM trusted_devices WHERE user_id=? AND device_hash=?',
                      (user_id, device_hash(device_token))).fetchone()
    return bool(row)


def trust_device(db, user_id, device_token):
    db.execute('INSERT INTO trusted_devices (id,user_id,device_hash,created_at) VALUES (?,?,?,?)',
               (str(uuid.uuid4()), user_id, device_hash(device_token), datetime.now(timezone.utc).isoformat()))
    db.commit()
