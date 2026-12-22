"""Business setup: industry (NAICS) and search keywords, lead limit, the
owner's own mailbox, the welcome email and the agent on/off switch.

The mailbox here is the "Other email" path: an address plus an app password. The
owner never types a host or a port -- they come from PROVIDERS by the address's
domain. Gmail has its own OAuth flow (app/gmail.py).
"""
import imaplib
import json
import re
import smtplib
import ssl
from pathlib import Path

from fastapi import HTTPException

from . import billing, gmail, naics, outlook
from .db import connect
from .settings import encrypt_password

ROOT = Path(__file__).resolve().parent
MAX_KEYWORDS = 50
KEYWORD_MIN, KEYWORD_MAX = 2, 60
WELCOME_MAX = 3000
POSTAL_MIN, POSTAL_MAX = 10, 1000
PRICE_UNITS = {'sq_ft': 'per sq ft', 'hour': 'per hour', 'item': 'per item', 'visit': 'per visit'}
PRICE_MAX, SERVICE_AREA_MAX = 1_000_000, 500
# Leads one business may ask search to find and process. Starter has no lead search.
LEAD_LIMITS = {'starter': 0, 'pro': 1000}
CHECK_TIMEOUT = 15

# domain -> (smtp host, smtp port, imap host, imap port). Login for both is the address.
PROVIDERS = {
    'yahoo.com': ('smtp.mail.yahoo.com', 587, 'imap.mail.yahoo.com', 993),
    'icloud.com': ('smtp.mail.me.com', 587, 'imap.mail.me.com', 993),
    'me.com': ('smtp.mail.me.com', 587, 'imap.mail.me.com', 993),
    'mac.com': ('smtp.mail.me.com', 587, 'imap.mail.me.com', 993),
    'zoho.com': ('smtp.zoho.com', 587, 'imap.zoho.com', 993),
    'zohomail.com': ('smtp.zoho.com', 587, 'imap.zoho.com', 993),
}
GMAIL_DOMAINS = frozenset({'gmail.com', 'googlemail.com'})
MAILBOX_MESSAGES = {
    'gmail': 'Use Connect Gmail for this address',
    'unknown': "We couldn't detect your email provider's settings. Contact support.",
    'signin': 'Could not sign in with this app password',
    'invalid': 'Enter your email address and app password',
}
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
PHONE_RE = re.compile(r'^[0-9+().\-\s]{5,40}$')
WELCOME_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['body'],
                  'properties': {'body': {'type': 'string'}}}


class MailboxError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

    @property
    def message(self):
        return MAILBOX_MESSAGES[self.code]


def _field(row, key):
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


# --- industry (NAICS) and keywords ---------------------------------------------

def niche(niche_id):
    """The chosen industry, by its 6-digit NAICS code. `keywords` stays in the
    returned shape for callers written against the old niches.json contract
    (board.py, app/parser.py) but default suggestions now come from the
    per-NAICS keyword catalog, not from here."""
    if not niche_id:
        return None
    row = naics.by_code().get(niche_id)
    return {'id': niche_id, 'label': row['title'], 'keywords': []} if row else None


def clean_keyword(text):
    return ' '.join(str(text or '').split())


def parse_keywords(text, extra=''):
    """One keyword per line. Case-insensitive duplicates are dropped; anything outside
    the length limits, or more than MAX_KEYWORDS, is refused rather than cut silently."""
    words, seen = [], set()
    for raw in str(text or '').replace('\r', '\n').split('\n') + [extra or '']:
        word = clean_keyword(raw)
        if not word:
            continue
        if not KEYWORD_MIN <= len(word) <= KEYWORD_MAX:
            raise HTTPException(400, f'Each keyword must be {KEYWORD_MIN}–{KEYWORD_MAX} characters')
        if word.casefold() in seen:
            continue
        seen.add(word.casefold())
        words.append(word)
    if len(words) > MAX_KEYWORDS:
        raise HTTPException(400, f'Use up to {MAX_KEYWORDS} keywords')
    return words


def stored_keywords(business):
    try:
        value = json.loads(_field(business, 'search_keywords') or '[]')
    except (TypeError, ValueError):
        return []
    return [clean_keyword(word) for word in value if isinstance(word, str) and clean_keyword(word)] \
        if isinstance(value, list) else []


def lead_limit_max(business, settings):
    if billing.is_client_zero(business, settings):
        return LEAD_LIMITS['pro']
    return LEAD_LIMITS.get(_field(business, 'plan') or '', 0)


# --- the form ------------------------------------------------------------------

def form_values(settings, business, fields):
    """Validated column values from the Business setup form. Raises 400 on bad input."""
    values = {key: (fields.get(key) or '').strip() for key in
              ('postal_address', 'sender_name', 'company_phone', 'company_website')}
    if 'name' in fields:
        name = (fields.get('name') or '').strip()
        if not 1 <= len(name) <= 200:
            raise HTTPException(400, 'Enter a business name (up to 200 characters)')
        values['name'] = name
    if values['postal_address'] and not POSTAL_MIN <= len(values['postal_address']) <= POSTAL_MAX:
        raise HTTPException(400, f'Mailing address must contain {POSTAL_MIN}–{POSTAL_MAX} characters')
    if len(values['sender_name']) > 120:
        raise HTTPException(400, 'Sender name is too long')
    if values['company_phone'] and not PHONE_RE.fullmatch(values['company_phone']):
        raise HTTPException(400, 'Enter a valid phone number')
    if values['company_website']:
        from urllib.parse import urlparse
        site = values['company_website']
        if '://' not in site:
            site = 'https://' + site
        parsed = urlparse(site)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or '.' not in parsed.hostname or len(site) > 500:
            raise HTTPException(400, 'Enter a valid website address')
        values['company_website'] = site
    # Without JavaScript the picker's hidden field cannot be edited at all;
    # a <noscript> text field carries the code instead, same pattern as
    # keywords_text below.
    niche_id = (fields['niche_text'] if 'niche_text' in fields else fields.get('niche', '')).strip()
    if niche_id and not naics.is_leaf(niche_id):
        raise HTTPException(400, 'Choose an industry from the list')
    values['niche'] = niche_id or None
    # Without JavaScript a <noscript> textarea carries the list instead of the hidden field.
    text = fields['keywords_text'] if 'keywords_text' in fields else fields.get('keywords', '')
    words = parse_keywords(text, fields.get('add_keyword', ''))
    values['search_keywords'] = json.dumps(words) if words else None
    welcome = (fields.get('welcome_email') or '').replace('\r\n', '\n').strip()
    if len(welcome) > WELCOME_MAX:
        raise HTTPException(400, f'Welcome email must be {WELCOME_MAX} characters or less')
    values['welcome_email'] = welcome or None
    limit = lead_limit_max(business, settings)
    if limit:  # Starter: the field is disabled and nothing is saved
        raw = (fields.get('lead_limit') or '').strip()
        if raw:
            try:
                number = int(raw)
            except ValueError:
                raise HTTPException(400, f'Leads to find must be a whole number from 1 to {limit}') from None
            if not 1 <= number <= limit:
                raise HTTPException(400, f'Leads to find must be a whole number from 1 to {limit}')
            values['lead_limit'] = number
        else:
            values['lead_limit'] = None
    # Pricing & service area no longer have their own Settings fields (2026-12
    # redesign: the agent reads these from uploaded-document facts instead) --
    # only touch either column when its own key is actually posted, so saving
    # any other part of this shared form never blanks a value set before.
    if any(key in fields for key in ('price_rule_unit', 'price_rule_amount', 'price_rule_minimum')):
        values['price_rule'] = parse_price_rule(fields)
    if 'service_area' in fields:
        service_area = (fields.get('service_area') or '').strip()
        if len(service_area) > SERVICE_AREA_MAX:
            raise HTTPException(400, f'Service area must be {SERVICE_AREA_MAX} characters or less')
        values['service_area'] = service_area or None
    return values


def _decimal_field(fields, key, label):
    raw = (fields.get(key) or '').strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        raise HTTPException(400, f'{label} must be a number') from None
    if not 0 <= value <= PRICE_MAX:
        raise HTTPException(400, f'{label} must be between 0 and {PRICE_MAX:,}')
    return value


def parse_price_rule(fields):
    """None clears the rule -- the agent then hands any price question to a
    person instead of guessing, exactly as it does today with nothing set."""
    unit = (fields.get('price_rule_unit') or '').strip()
    amount = _decimal_field(fields, 'price_rule_amount', 'Price')
    minimum = _decimal_field(fields, 'price_rule_minimum', 'Minimum price')
    if not unit and amount is None:
        return None
    if unit and unit not in PRICE_UNITS:
        raise HTTPException(400, 'Choose a pricing unit from the list')
    if amount is None:
        raise HTTPException(400, 'Enter a price for your pricing rule')
    if not unit:
        raise HTTPException(400, 'Choose a pricing unit for your price')
    rule = {'unit': unit, 'price_per_unit': amount}
    if minimum is not None:
        rule['minimum'] = minimum
    return json.dumps(rule)


def price_rule_view(business):
    """The owner's configured pricing rule, parsed for the settings form. None
    when it is unset or was left over the DB in a shape this form no longer
    writes (a hand-edited row, for instance) -- shown as blank either way."""
    raw = _field(business, 'price_rule')
    if not raw:
        return None
    try:
        rule = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(rule, dict) or rule.get('unit') not in PRICE_UNITS:
        return None
    try:
        rule['price_per_unit'] = float(rule['price_per_unit'])
    except (KeyError, TypeError, ValueError):
        return None
    return rule


# --- agent on/off ----------------------------------------------------------------

def has_mailing_address(business):
    return len((_field(business, 'postal_address') or '').strip()) >= POSTAL_MIN


def set_agent(settings, business_id, on):
    with connect(settings.db_path) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM businesses WHERE id=?', (business_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'Business not found')
        if on and not has_mailing_address(row):
            raise HTTPException(400, 'Add your mailing address to start')
        db.execute('UPDATE businesses SET outreach_paused=? WHERE id=?', (0 if on else 1, business_id))


# --- the owner's mailbox -----------------------------------------------------------

def mailbox_view(business):
    """What the Your mailbox section shows. Reads a raw row (with the *_enc columns)."""
    if gmail.is_connected(business):
        return {'kind': 'gmail', 'address': business['gmail_address'],
                'disconnect': '/app/settings/gmail/disconnect'}
    if outlook.is_connected(business):
        return {'kind': 'outlook', 'address': business['outlook_address'],
                'disconnect': '/app/settings/outlook/disconnect'}
    if gmail.needs_reconnect(business):
        return {'kind': 'gmail_reconnect', 'address': business['gmail_address']}
    if outlook.needs_reconnect(business):
        return {'kind': 'outlook_reconnect', 'address': business['outlook_address']}
    if business['smtp_host'] and business['smtp_user'] and business['smtp_password_enc']:
        return {'kind': 'other', 'address': business['smtp_user'],
                'disconnect': '/app/settings/other-email/disconnect'}
    return {'kind': None}


def detect_provider(address, overrides=None):
    """Yahoo/iCloud/Zoho are recognized by domain and need no input from the
    owner. A domain we don't know (the "Other" tile) can still connect if the
    owner types both hosts themselves."""
    address = (address or '').strip().lower()
    if len(address) > 254 or not EMAIL_RE.match(address):
        raise MailboxError('invalid')
    domain = address.rsplit('@', 1)[1]
    if domain in GMAIL_DOMAINS:
        raise MailboxError('gmail')
    if domain in PROVIDERS:
        smtp_host, smtp_port, imap_host, imap_port = PROVIDERS[domain]
        return {'address': address, 'smtp_host': smtp_host, 'smtp_port': smtp_port,
                'imap_host': imap_host, 'imap_port': imap_port}
    smtp_host = (overrides or {}).get('smtp_host', '').strip()
    imap_host = (overrides or {}).get('imap_host', '').strip()
    if not smtp_host or not imap_host:
        raise MailboxError('unknown')
    try:
        smtp_port = int((overrides or {}).get('smtp_port') or 587)
        imap_port = int((overrides or {}).get('imap_port') or 993)
    except ValueError:
        raise MailboxError('invalid') from None
    return {'address': address, 'smtp_host': smtp_host, 'smtp_port': smtp_port,
            'imap_host': imap_host, 'imap_port': imap_port}


def check_smtp(host, port, user, password):
    with smtplib.SMTP(host, port, timeout=CHECK_TIMEOUT) as client:
        client.starttls(context=ssl.create_default_context())
        client.login(user, password)
        client.quit()


def check_imap(host, port, user, password):
    client = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=CHECK_TIMEOUT)
    try:
        client.login(user, password)
    finally:
        try:
            client.logout()
        except Exception:
            pass


def connect_other(settings, business_id, address, password, overrides=None):
    """Detect the provider, prove the app password signs in to both SMTP and IMAP,
    then save. Nothing is written when any step fails."""
    password = (password or '').strip()
    if not password or len(password) > 200:
        raise MailboxError('invalid')
    target = detect_provider(address, overrides)
    encrypted = encrypt_password(settings, password)  # fail closed before any network call
    try:
        check_smtp(target['smtp_host'], target['smtp_port'], target['address'], password)
        check_imap(target['imap_host'], target['imap_port'], target['address'], password)
    except Exception:
        raise MailboxError('signin') from None
    values = {'smtp_host': target['smtp_host'], 'smtp_port': target['smtp_port'], 'smtp_user': target['address'],
              'smtp_password_enc': encrypted, 'imap_host': target['imap_host'], 'imap_port': target['imap_port'],
              'imap_user': target['address'], 'imap_password_enc': encrypted}
    with connect(settings.db_path) as db:
        db.execute('BEGIN IMMEDIATE')
        previous = db.execute('SELECT * FROM businesses WHERE id=?', (business_id,)).fetchone()
        if not previous:
            raise HTTPException(404, 'Business not found')

        def changed(key):
            return (previous[key] or '').strip().lower() != str(values[key]).lower()
        # Same rules the old SMTP/IMAP form had: a new inbox forgets the read cursor,
        # a new mailbox restarts warmup. A new app password alone changes neither.
        if changed('imap_host') or changed('imap_user'):
            values.update(imap_last_uid=None, imap_uidvalidity=None)
        if any(changed(key) for key in ('smtp_host', 'smtp_user', 'imap_host', 'imap_user')):
            values.update(mailbox_first_sent_at=None, mailbox_generation=previous['mailbox_generation'] + 1)
        db.execute('UPDATE businesses SET ' + ','.join(key + '=?' for key in values) + ' WHERE id=?',
                   (*values.values(), business_id))
    return target['address']


def disconnect_other(settings, business_id):
    with connect(settings.db_path) as db:
        db.execute(
            'UPDATE businesses SET smtp_host=NULL,smtp_port=NULL,smtp_user=NULL,smtp_password_enc=NULL,'
            'imap_host=NULL,imap_port=NULL,imap_user=NULL,imap_password_enc=NULL,'
            'imap_last_uid=NULL,imap_uidvalidity=NULL,mailbox_first_sent_at=NULL,'
            'mailbox_generation=mailbox_generation+1 WHERE id=?', (business_id,))


# --- welcome email ---------------------------------------------------------------

def draft_welcome(business_id, text, niche_id, keywords, *, ask=None):
    """Help me write: a draft from the current text, niche and keywords. Never saved here."""
    if ask is None:
        from .llm import ask
    chosen = niche(niche_id)
    user = '\n'.join([
        'NICHE: ' + (chosen['label'] if chosen else 'not chosen'),
        'KEYWORDS: ' + (', '.join(keywords[:MAX_KEYWORDS]) or 'none'),
        'CURRENT TEXT:',
        (text or '').strip()[:WELCOME_MAX],
    ])
    system = (ROOT / 'prompts' / 'welcome_draft.md').read_text(encoding='utf-8')
    payload = ask(system, user, schema=WELCOME_SCHEMA, purpose='welcome_draft', business_id=business_id)
    body = str(payload.get('body') or '').strip()
    if not body:
        raise ValueError('empty draft')
    return body[:WELCOME_MAX]
