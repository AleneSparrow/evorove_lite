"""Cycle 2: write first, read the reply, lead the sale, hand over the offer.

Logic ported from evorove, architecture left behind:
- `draft_first_email` (outreach_service.py) and the "pain first, then touch"
  commits of 26 Oct 2026: the letter opens with the observed pain, not the offer.
- `SalesPolicyEngine` (engine/sales_policy.py): one governed move per inbound
  message, chosen by code. The model never picks the move, only phrases it.
- `SalesPolicyValidator` (engine/sales_response_validator.py): the one boundary
  every candidate passes before a customer sees it. A violation falls back to
  the move's safe wording instead of sending what the model wrote.
- `EmailInboxService` (email_inbox_service.py): quoted-text stripping, opt-out
  detection, automatic-reply detection, threading by Message-ID.

No SMS, ever: a person reachable only by phone is never contacted (TCPA).
"""
import imaplib
import json
import re
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr
from uuid import uuid4

from . import billing, calendar, gmail, guards, outlook, people_card
from . import llm as llm_api
from .db import ROOT, connect, now
from .keys import available

ask = llm_api.ask
from .settings import decrypt_password, load

SMTP_TIMEOUT = 15
IMAP_TIMEOUT = 20
MAX_PER_POLL = 50
TEXT_LIMIT = 4000
PAIN_MAX = 500
SUBJECT_MAX = 60
BODY_MAX = 2000

# Ported verbatim from sales_response_validator.py: the two regexes are the
# whole reason a generated letter can be trusted.
UNAUTHORIZED_EXECUTION = re.compile(
    r"\b(?:your (?:booking|appointment) is confirmed|you(?:'ve| have) been booked|"
    r'payment (?:was|has been) processed|refund (?:was|has been) issued|'
    r'discount (?:was|has been) applied)\b', re.IGNORECASE)
SENSITIVE_CLAIM = re.compile(
    r'(?:[$€£]\s?\d[\d,.]*|\b\d{1,3}\s*%|\b(?:discount|guarantee|guaranteed|'
    r'free (?:trial|consultation|service|visit|estimate|upgrade)|for free|no cost|'
    r'limited time|only \d+ (?:spots?|slots?) left)\b)', re.IGNORECASE)
# A domain with no scheme (acme-clinic.com, bit.ly/abc123) is still a link, so
# it is matched directly: a letter/digit run, a dot, a 2+ letter TLD, with no
# space around the dot -- the one thing that is never true of a sentence's own
# closing full stop (always followed by whitespace or the end of the text) or
# an abbreviation like "e.g." (never 2+ letters after the dot).
URL_OR_CONTACT = re.compile(
    r'https?://|www\.|<[a-z][^>]*>|'
    r'\b[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.[a-z]{2,24}(?:/\S*)?\b|'
    r'\S+@\S+\.\S+|\+?\d[\d ()\-]{8,}\d', re.IGNORECASE)

# Words that mark a "name" as a company, department or role label rather than
# a person -- the search agent sometimes hands over a business name or a team
# label when it cannot find an actual decision maker.
COMPANY_WORDS = frozenset((
    'llc inc incorporated corp corporation co company group holdings solutions '
    'services enterprises industries partners associates consulting team staff '
    'department dept support sales marketing admin administration office ltd plc '
    'clinic practice studio agency firm front desk reception receptionist manager '
    'owner founder representative rep contact billing accounts operations ops '
    'customer client help hr'
).split())
# Title case only: a real first/last name, not an all-caps label or a stray
# token. The optional apostrophe/hyphen segment covers "O'Brien", "D'Angelo",
# "Smith-Jones"; the leading part may be a single letter ("O") so it does too.
NAME_WORD = re.compile(r"^[A-Z][a-z]*(?:['\-][A-Z]?[a-z]+)?$")

QUOTE_START = re.compile(r'^(>|On .+wrote:\s*$|-{2,}\s*Original Message|From:\s|Sent from my )', re.IGNORECASE)
AUTO_SUBJECT = re.compile(r'^(automatic reply|auto(matic)?[- ]?reply|out of (the )?office|auto:)', re.IGNORECASE)
OPT_OUT_LINE = frozenset({'no', 'no thanks', 'no thank you', 'nope', 'stop', 'unsubscribe', 'remove',
                          'remove me', 'please remove me', 'not interested', 'no interest'})
OPT_OUT_ANYWHERE = re.compile(
    r'\b(unsubscribe|remove me|take me off|stop (emailing|contacting|writing|sending)|'
    r"do not (email|contact)|don'?t (email|contact)|not interested)\b", re.IGNORECASE)
HOSTILE = re.compile(r'\b(spam|scam|report (you|this)|fcc|ftc|attorney|lawyer|sue you|harass\w*)\b', re.IGNORECASE)

GREET, ASK_DISCOVERY, CONFIRM_NEED, PRESENT_VALUE = 'greet', 'ask_discovery', 'confirm_need', 'present_value'
DIAGNOSE_OBJECTION, ANSWER_OBJECTION = 'diagnose_objection', 'answer_objection'
OFFER, NURTURE, END_CONTACT, HANDOFF = 'offer', 'nurture', 'end_contact', 'handoff'
BOOK_MEETING, MEETING_BOOKED = 'book_meeting', 'meeting_booked'
WANTS_MEETING = re.compile(
    r'\b(meet(ing)?|call|schedule|book (a )?time|calendar|zoom|google meet)\b', re.I)

# A handoff's and a closing's exact wording are server-controlled, as in the old
# validator: these two moves are never phrased by the model.
VERBATIM_MOVES = frozenset({HANDOFF, END_CONTACT, MEETING_BOOKED})

# One honest sentence per move. Used when the model is unavailable or writes
# something the validator rejects -- never an improvised answer.
SAFE_FALLBACK = {
    ASK_DISCOVERY: 'Thanks for writing back. What is the part of this that costs you the most time right now?',
    CONFIRM_NEED: 'Thanks — so I have it right: that is the problem you want solved first?',
    PRESENT_VALUE: 'Thanks for the detail. I think this is close to what we do; may I send you the specifics?',
    DIAGNOSE_OBJECTION: 'That is fair. So I answer the right thing: is it the cost, the timing, or the fit?',
    ANSWER_OBJECTION: 'That is a fair point, and I would rather answer it properly than quickly. May I come back to you on it?',
    OFFER: 'Here is what I can put in front of you.',
    NURTURE: 'Understood, and no pressure from me. If this moves up your list later, write back and I will pick it up.',
    END_CONTACT: 'Understood — I will leave it there. Thank you for the reply.',
    HANDOFF: 'Thanks for writing. This deserves a proper answer from a person rather than a quick one from me, '
             'so I am passing it on and someone will come back to you.',
    BOOK_MEETING: 'Here are the next times that work.',
    MEETING_BOOKED: 'You are booked. A calendar invitation is on its way.',
}

CALENDAR_HOLD = 'Let me check my calendar and get back to you with a time.'
BOTH_ASK = (
    "I can hold a time once I know how to reach you. "
    "An email, a phone number, WhatsApp, Telegram — any one of those is enough."
)


def guest_email(person):
    """A real mailbox. Placeholders cannot be invited."""
    return people_card.real_email((person or {}).get('email'))


def reach_ready(person):
    return any((person.get(key) or '').strip() for key in ('phone', 'preferred_contact', 'contact_value'))


def booking_gap(settings, person):
    """None when the card has any one contact. A name alone does not count."""
    if person and (guest_email(person) or reach_ready(person)):
        return None
    return 'both'


def meeting_confirmation(business, person, meeting):
    """Date in the stored timezone, the Meet link or address, and how we will reach them."""
    when = calendar.format_when(meeting, (meeting or {}).get('timezone') or business.get('calendar_timezone'))
    lines = ['You are booked for ' + (when or 'the time you chose') + '.']
    link = (meeting or {}).get('meet_link') or ''
    if str(link).startswith('https://'):
        lines.append(link)
    elif (meeting or {}).get('location'):
        lines.append(meeting['location'])
    if guest_email(person):
        lines.append('A calendar invitation is on its way.')
    else:
        how = ((person.get('preferred_contact') or person.get('phone') or person.get('contact_value')
                 or 'the contact you gave me')).strip()
        lines.append('I will reach you by ' + how + '.')
    return '\n'.join(lines)

ANALYSIS_FIELDS = {'problem': '', 'desired_outcome': '', 'objection': '', 'objection_cause': '',
                   'ready': False, 'hostile': False, 'requires_human': False, 'wants_meeting': False}
ANALYSIS_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': sorted(ANALYSIS_FIELDS), 'properties': {
    name: {'type': 'boolean' if isinstance(default, bool) else 'string'}
    for name, default in ANALYSIS_FIELDS.items()}}
REPLY_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['body'],
                'properties': {'body': {'type': 'string'}}}

_SETTINGS = None




def settings_or_default(settings):
    global _SETTINGS
    if settings:
        return settings
    if _SETTINGS is None:
        _SETTINGS = load()
    return _SETTINGS


def prompt(name):
    return (ROOT / 'app/prompts' / name).read_text()


# --- the first letter -------------------------------------------------------

def usable_pain(value):
    """A pain the letter may open with: one concrete clause, not a label."""
    pain = ' '.join((value or '').split()).strip()
    if not pain or len(pain) > PAIN_MAX or len(pain.split()) < 3:
        return None
    # The opening sentence ends with exactly one full stop, so anything the
    # search agent packed after the first sentence is dropped rather than quoted.
    return pain.split('.')[0].strip().rstrip('.,;:') or None


def usable_person_name(value):
    """A name the letter may greet by first name: 1-3 title-case words, no line
    break, none of them a company or department word. Anything else -- a
    business name, a role label, a parsing accident -- greets "Hi," instead."""
    text = (value or '').strip()
    if not text or '\n' in text or '\r' in text:
        return None
    words = text.split()
    if not 1 <= len(words) <= 3:
        return None
    if any(not NAME_WORD.match(word) or word.casefold() in COMPANY_WORDS for word in words):
        return None
    return words[0]


def first_subject(business, person):
    first_name = usable_person_name(person['name'])
    company = (business['name'] or 'our team').strip()
    return (('A note for ' + first_name) if first_name else ('A note from ' + company))[:SUBJECT_MAX]


def welcome_letter(business, person):
    """The owner's own welcome email, when they wrote one. Returns (subject, body)
    without the footer, or None to fall back to first_letter. {first_name} becomes the
    lead's first name or "there"; {company} becomes the lead's company, or nothing."""
    template = (business.get('welcome_email') or '').replace('\r\n', '\n').strip()
    if not template:
        return None
    body = (template.replace('{first_name}', usable_person_name(person.get('name')) or 'there')
            .replace('{company}', ' '.join((person.get('company') or '').split())))
    # An empty {company} must not leave a double space behind.
    body = '\n'.join(re.sub(r'[ \t]{2,}', ' ', line).rstrip() for line in body.split('\n')).strip()
    return first_subject(business, person), body


def first_letter(business, person):
    """Pain first, then touch. Returns (subject, body) without the footer."""
    first_name = usable_person_name(person['name'])
    greeting = 'Hi ' + first_name + ',' if first_name else 'Hi,'
    company = (business['name'] or 'our team').strip()
    pain = usable_pain(person['pain'])
    opening = ('Something I noticed: ' + pain + '.') if pain else (
        'I wrote because of what your team is working on right now.')
    segment = (person['segment'] or '').strip().rstrip('.')
    about = (company + ' is for ' + segment + '.') if segment else ('I am with ' + company + '.')
    body = '\n\n'.join([greeting, opening, about,
                        'Is that worth a quick look on your side?',
                        (business['sender_name'] or company).strip()])
    ok, _ = validate(opening + '\n' + about, GREET, '')
    if not ok:
        return None  # a pain or segment carrying a claim or a link is never quoted
    return first_subject(business, person), body


# --- policy and validation --------------------------------------------------

def analysis_from(payload):
    """AI output is untrusted: coerce every field, keep nothing extra."""
    if not isinstance(payload, dict):
        raise ValueError('Analysis is not an object')
    result = {}
    for field, default in ANALYSIS_FIELDS.items():
        value = payload.get(field, default)
        if isinstance(default, bool):
            result[field] = value is True
        else:
            result[field] = ' '.join(str(value or '').split())[:200]
    return result


def decide(analysis, sent_moves, business):
    """One governed move. Precedence is the old SalesPolicyEngine's, trimmed to
    email: no booking, no callback, no owner-fact round trip."""
    if analysis['requires_human']:
        return HANDOFF
    if analysis['objection']:
        return ANSWER_OBJECTION if analysis['objection_cause'] else DIAGNOSE_OBJECTION
    if not analysis['problem'] or not analysis['desired_outcome']:
        return ASK_DISCOVERY
    if CONFIRM_NEED not in sent_moves:
        return CONFIRM_NEED
    if (calendar.connected(business) and BOOK_MEETING not in sent_moves
            and analysis.get('wants_meeting')):
        return BOOK_MEETING
    # One offer per person, ever. A second "I'm ready" does not get a second
    # link -- whatever they actually asked is answered above (objection,
    # missing discovery); anything left over is a plain, link-free check-in.
    if OFFER not in sent_moves and analysis['ready'] and business['offer_text'] and business['payment_link']:
        return OFFER
    if PRESENT_VALUE not in sent_moves:
        return PRESENT_VALUE
    return NURTURE


def validate(text, move, allowed_facts):
    """The one authorization boundary. Returns (ok, problems)."""
    problems = []
    text = (text or '').strip()
    if not text or len(text) > BODY_MAX:
        problems.append('length')
    if UNAUTHORIZED_EXECUTION.search(text):
        problems.append('unauthorized_execution')
    if URL_OR_CONTACT.search(text):
        problems.append('link_or_contact_detail')
    for claim in SENSITIVE_CLAIM.findall(text):
        if claim.casefold() not in allowed_facts.casefold():
            problems.append('ungrounded_claim')
            break
    return not problems, problems


def compose_reply(business, person, inbound, analysis, move, *, llm=None, settings=None, google=None, now_utc=None, strict=False):
    """Phrase the decided move, validate it, fall back when it does not pass."""
    if move in VERBATIM_MOVES:
        body = SAFE_FALLBACK[move]
        return _sign(business, _with_slots(body, move, business, person, settings, google, now_utc))
    facts = business['offer_text'] or '' if move in {PRESENT_VALUE, ANSWER_OBJECTION, OFFER, BOOK_MEETING} else ''
    text = ''
    if llm is not None or available(settings or load(), business['id']):
        try:
            answer = (llm or llm_api.ask)(
                prompt('sales_reply.md'),
                json.dumps({'APPROVED_MOVE': move, 'ALLOWED_FACTS': facts,
                            'OBSERVED_PAIN': person['pain'], 'PROSPECT_NAME': usable_person_name(person['name']) or '',
                            'SELLER': business['sender_name'] or business['name'],
                            'ANALYSIS': analysis, 'CUSTOMER_CONTENT': inbound[:TEXT_LIMIT]},
                           ensure_ascii=False),
                schema=REPLY_SCHEMA, purpose='sales_reply', business_id=business['id'])
            if isinstance(answer, dict):
                text = str(answer.get('body') or '')
        except Exception:
            if strict:
                raise
            text = ''
    ok, _ = validate(text, move, facts)
    body = text.strip() if ok else SAFE_FALLBACK[move]
    if move == OFFER:
        body = body + '\n\n' + business['offer_text'].strip() + '\n\n' + billing.payment_link_for(business, person['id'])
    body = _with_slots(body, move, business, person, settings, google, now_utc)
    return _sign(business, body)


def _sign(business, body):
    return body + '\n\n' + (business['sender_name'] or business['name'] or '').strip()


SLOT_CHOICE = re.compile(r'\s*Reply with [\d, or]+, or open a link to confirm\.?', re.I)


def slot_choice_line(count):
    if count < 1:
        return ''
    if count == 1:
        listed = '1'
    else:
        listed = ', '.join(str(i) for i in range(1, count)) + f' or {count}'
    return f'Reply with {listed}, or open a link to confirm.'


def _apply_slot_choice(body, count):
    cleaned = SLOT_CHOICE.sub('', body or '').strip()
    line = slot_choice_line(count)
    return f'{cleaned}\n\n{line}' if line else cleaned


def ask_booking_contact(business, person, inbound, *, llm=None, settings=None, strict=False):
    """Ask for one way to reach them. No times and no links until any contact exists."""
    settings = settings or load()
    text = ''
    instruction = (
        'Ask for one way to reach them. An email, a phone number, WhatsApp, or Telegram is enough. '
        'Do not require a name, and do not require an email if another contact will do. Do not offer times.')
    if llm is not None or available(settings, business['id']):
        try:
            answer = (llm or llm_api.ask)(
                prompt('sales_reply.md'),
                json.dumps({'APPROVED_MOVE': ASK_DISCOVERY, 'ALLOWED_FACTS': '',
                            'OBSERVED_PAIN': person.get('pain') or '', 'PROSPECT_NAME': person.get('name') or '',
                            'SELLER': business.get('sender_name') or business.get('name') or '',
                            'ANALYSIS': instruction,
                            'CUSTOMER_CONTENT': (inbound or '')[:TEXT_LIMIT]}, ensure_ascii=False),
                schema=REPLY_SCHEMA, purpose='sales_reply', business_id=business['id'])
            if isinstance(answer, dict):
                text = str(answer.get('body') or '')
        except Exception:
            if strict:
                raise
            text = ''
    folded = text.lower()
    covers = ('email' in folded and any(word in folded for word in ('whatsapp', 'telegram', 'phone', 'enough'))
              and '/book/' not in text and 'http' not in folded)
    if not covers:
        text = BOTH_ASK
    return _sign(business, text)


def _with_slots(body, move, business, person, settings, google, now_utc):
    if move != BOOK_MEETING or not settings:
        return body
    gap = booking_gap(settings, person)
    if gap:
        return BOTH_ASK
    with connect(settings.db_path) as db:
        full = calendar.load_business(db, business['id'])
        try:
            slots = calendar.offer_slots(db, full, person, settings=settings, client=google, now=now_utc)
        except calendar.Disconnected:
            from .notify import calendar_reconnect
            calendar_reconnect(settings, business['id'])
            return CALENDAR_HOLD
        if slots is None:
            return CALENDAR_HOLD
        if not slots:
            return body + '\n\nI do not have an open time in the next two weeks. Write back and I will check again.'
        body = _apply_slot_choice(body, len(slots))
        lines = []
        for index, slot in enumerate(slots, 1):
            link = calendar.issue_book_link(db, settings, business['id'], person['id'], slot['token'])
            lines.append(f'{index}. {slot["label"]}\n{link}')
        return body + '\n\n' + '\n'.join(lines)


# --- mail transports (injected in tests; no network there) ------------------

def smtp_send(target, message):
    with smtplib.SMTP(target['host'], target['port'], timeout=SMTP_TIMEOUT) as client:
        client.starttls(context=ssl.create_default_context())
        client.login(target['user'], target['password'])
        client.send_message(message)


def imap_fetch(target, last_uid, last_uidvalidity=None):
    """New INBOX messages after last_uid, read-only. The first read only records
    where the inbox is, so old mail is never mistaken for a reply.

    Returns (messages, newest_uid, uidvalidity). UIDVALIDITY identifies this
    incarnation of the mailbox: a provider may reuse UIDs after a rebuild, so a
    changed value means the stored last_uid no longer means anything. In that
    case we fall back to reading the last 7 days by date; handle_reply's
    Message-ID check keeps that re-read from duplicating an answered message.
    """
    client = imaplib.IMAP4_SSL(target['host'], target['port'], ssl_context=ssl.create_default_context(),
                               timeout=IMAP_TIMEOUT)
    try:
        client.login(target['user'], target['password'])
        client.select('INBOX', readonly=True)
        # getattr/.get, not an attribute/index access: a minimal IMAP4_SSL test
        # double (real imaplib always has this) still gets a valid, if inert,
        # uidvalidity of 0 instead of an AttributeError.
        untagged = getattr(client, 'untagged_responses', {}) or {}
        uidvalidity = int((untagged.get('UIDVALIDITY') or [b'0'])[0])
        reset = last_uid is not None and last_uidvalidity is not None and uidvalidity != last_uidvalidity
        if last_uid is None:
            _, data = client.uid('SEARCH', None, 'ALL')
            uids = sorted(int(uid) for uid in (data[0] or b'').split())
            return [], (uids[-1] if uids else 0), uidvalidity
        if reset:
            since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime('%d-%b-%Y')
            _, data = client.uid('SEARCH', None, 'SINCE', since)
            candidates = sorted(int(uid) for uid in (data[0] or b'').split())
        else:
            _, data = client.uid('SEARCH', None, 'UID %d:*' % (last_uid + 1))
            candidates = [uid for uid in sorted(int(uid) for uid in (data[0] or b'').split()) if uid > last_uid]
        messages = []
        for uid in candidates[:MAX_PER_POLL]:
            _, parts = client.uid('FETCH', str(uid), '(BODY.PEEK[])')
            raw = next((part[1] for part in parts if isinstance(part, tuple)), None)
            if raw is not None:
                messages.append(parse_email(uid, raw))
        return messages, (messages[-1]['uid'] if messages else last_uid), uidvalidity
    finally:
        try:
            client.logout()
        except Exception:
            pass


def parse_email(uid, raw):
    message = message_from_bytes(raw, policy=policy.default)
    part = message.get_body(preferencelist=('plain',))
    subject = str(message.get('Subject') or '')
    auto = str(message.get('Auto-Submitted') or 'no').strip().casefold()
    return {'uid': uid,
            'message_id': str(message.get('Message-ID') or '<uid-%d-%s@unknown>' % (uid, uuid4())).strip(),
            'from': parseaddr(str(message.get('From') or ''))[1].strip().lower(),
            'subject': subject, 'text': part.get_content() if part is not None else '',
            'in_reply_to': (str(message.get('In-Reply-To')).strip() if message.get('In-Reply-To') else ''),
            'references': (str(message.get('References')).strip() if message.get('References') else ''),
            'automatic': (auto != 'no' or str(message.get('Precedence') or '').strip().casefold()
                          in {'bulk', 'junk', 'auto_reply', 'list'}
                          or message.get('X-Autoreply') is not None
                          or bool(AUTO_SUBJECT.match(subject.strip())))}


def reply_text(text):
    """The new part of a reply, without the quoted thread under it."""
    kept = []
    for line in (text or '').replace('\r\n', '\n').split('\n'):
        if QUOTE_START.match(line.strip()):
            break
        kept.append(line)
    return '\n'.join(kept).strip()[:TEXT_LIMIT]


def is_opt_out(text):
    first_line = next((line for line in text.split('\n') if line.strip()), '')
    normalized = re.sub(r"[^a-z' ]", '', first_line.casefold()).strip()
    return normalized in OPT_OUT_LINE or bool(OPT_OUT_ANYWHERE.search(text[:500]))


# --- sending ----------------------------------------------------------------

def mailbox(settings, business, protocol):
    if protocol == 'gmail' or (protocol == 'smtp' and gmail.is_connected(business)):
        return {'kind': 'gmail', 'address': gmail.from_address(business)}
    if protocol == 'outlook' or (protocol == 'smtp' and outlook.is_connected(business)):
        return {'kind': 'outlook', 'address': outlook.from_address(business)}
    password = decrypt_password(settings, business[protocol + '_password_enc'])
    return {'host': business[protocol + '_host'], 'port': business[protocol + '_port'] or (587 if protocol == 'smtp' else 993),
            'user': business[protocol + '_user'], 'password': password, 'kind': protocol}


def default_send(settings, business):
    if gmail.is_connected(business):
        def send(target, message):
            return gmail.send_message(settings, business, message)
        return send
    if outlook.is_connected(business):
        def send(target, message):
            return outlook.send_message(settings, business, message)
        return send
    return smtp_send


def build_message(business, person, subject, body, headers):
    message = EmailMessage()
    address = gmail.from_address(business) or 'unknown@localhost'
    message['From'] = formataddr(((business['sender_name'] or business['name'] or '').strip(), address))
    message['To'] = person['email']
    message['Subject'] = subject
    message['Message-ID'] = make_msgid(domain=address.rsplit('@', 1)[-1])
    for name, value in headers.items():
        message[name] = value
    message.set_content(body)
    return message


def mailbox_daily_limit(business, moment):
    first = business['mailbox_first_sent_at']
    days = max(0, (moment - datetime.fromisoformat(first)).days) if first else 0
    return min(business['daily_cap'] or 20, 10 + 5 * days)


def reserve_send(settings, business, moment):
    """Count in-flight SMTP too: two concurrent jobs cannot overshoot the cap."""
    with connect(settings.db_path) as db:
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('SELECT * FROM businesses WHERE id=?', (business['id'],)).fetchone()
        if current['mailbox_generation'] != business['mailbox_generation']:
            return None
        day = guards._owner_day_start(settings, moment)
        used = db.execute('SELECT count(*) FROM mailbox_sends WHERE business_id=? AND generation=? AND created_at>=?',
                          (business['id'], current['mailbox_generation'], day)).fetchone()[0]
        if used >= mailbox_daily_limit(current, moment):
            db.execute("INSERT INTO log(business_id,event,detail,created_at) VALUES (?,'send_blocked','mailbox_daily_cap',?)",
                       (business['id'], now()))
            return None
        reservation = str(uuid4())
        db.execute('INSERT INTO mailbox_sends VALUES (?,?,?,?)',
                   (reservation, business['id'], current['mailbox_generation'], moment.isoformat()))
        return reservation


def deliver(settings, business, person, subject, body, move, *, send, headers=None, now_utc=None, thread_id=None):
    """Send one letter and record it, or record why it did not go. Returns the
    stored message id, or None when SMTP refused."""
    person_id, address = person['id'], person['email']
    chat_link = False
    full = body
    if move != GREET and int(business.get('widget_chat_link') or 0) == 1:
        from . import chat
        with connect(settings.db_path) as db:
            already = db.execute(
                "SELECT 1 FROM log WHERE business_id=? AND person_id=? AND event='chat_link_sent'",
                (business['id'], person_id)).fetchone()
        if not already:
            full += '\nPrefer to reply in chat: ' + chat.page_url(settings, business['id'], person_id) + '\n'
            chat_link = True
    full += guards.footer(business['id'], person_id, settings=settings)
    message = build_message(business, person, subject, full,
                            {**guards.unsubscribe_headers(settings, business['id'], person_id), **(headers or {})})
    if thread_id:
        message._gmail_thread_id = thread_id
    moment = now_utc or datetime.now(timezone.utc)
    reservation = None
    if move == GREET:
        reservation = reserve_send(settings, business, moment)
        if reservation is None:
            return None
    else:
        # Replies have their own REPLY_CAP and all ordinary guards, but never
        # consume the first-letter allowance or start the warmup clock.
        allowed, _ = guards.can_send(business['id'], address, moment, settings=settings, kind='reply')
        if not allowed:
            return None
        with connect(settings.db_path) as db:
            current = db.execute('SELECT mailbox_generation FROM businesses WHERE id=?', (business['id'],)).fetchone()
        if not current or current['mailbox_generation'] != business['mailbox_generation']:
            return None
    try:
        send(mailbox(settings, business, 'smtp'), message)
    except Exception as exc:
        # Only the server rejecting THIS address counts against the address. An
        # auth, TLS or connection problem is the owner's to fix and must not
        # quietly suppress everyone it happened to interrupt.
        mailbox_fault = (smtplib.SMTPAuthenticationError, smtplib.SMTPConnectError,
                         smtplib.SMTPHeloError, smtplib.SMTPServerDisconnected)
        if isinstance(exc, gmail.GmailAuthError):
            event = 'smtp_error'
            gmail.mark_reconnect_needed(settings, business)
        elif isinstance(exc, outlook.OutlookAuthError):
            event = 'smtp_error'
            outlook.mark_reconnect_needed(settings, business)
        elif isinstance(exc, smtplib.SMTPRecipientsRefused):
            event = 'bounce'
        elif isinstance(exc, mailbox_fault):
            event = 'smtp_error'
        elif isinstance(exc, smtplib.SMTPResponseException) and 500 <= (exc.smtp_code or 0) < 600:
            event = 'send_failed'
        else:
            event = 'smtp_error'
        with connect(settings.db_path) as db:
            db.execute('DELETE FROM mailbox_sends WHERE id=?', (reservation,))
            db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                       (business['id'], person_id, event, address.lower(), now()))
        if event == 'bounce':
            guards.suppress(settings, business['id'], address, 'bounce')
        return None
    message_id = str(uuid4())
    stage = {GREET: 'in_progress', OFFER: 'offer_made'}.get(move)
    with connect(settings.db_path) as db:
        if move == GREET:
            db.execute('UPDATE businesses SET mailbox_first_sent_at=COALESCE(mailbox_first_sent_at,?) WHERE id=? AND mailbox_generation=?',
                       (moment.isoformat(), business['id'], business['mailbox_generation']))
        db.execute('INSERT INTO messages(id,person_id,direction,subject,body,smtp_message_id,in_reply_to,move,gmail_thread_id,created_at)'
                   " VALUES (?,?,'out',?,?,?,?,?,?,?)",
                   (message_id, person_id, subject, full, message['Message-ID'],
                    (headers or {}).get('In-Reply-To'), move, getattr(message, '_gmail_thread_id', None), now()))
        db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                   (business['id'], person_id, 'sent', move or '', now()))
        if (move or '').lower() == 'offer':
            db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                       (business['id'], person_id, 'offer', move, now()))
        if stage:
            db.execute('UPDATE people SET stage=?,last_move=?,updated_at=? WHERE id=?',
                       (stage, move, now(), person_id))
        else:
            db.execute('UPDATE people SET last_move=?,updated_at=? WHERE id=?', (move, now(), person_id))
        if chat_link:
            db.execute(
                "INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)",
                (business['id'], person_id, 'chat_link_sent', 'reply', now()))
    return message_id


def send_first_letters(business_id: str, *, settings=None, send=None, now_utc=None) -> int:
    """One pain-first letter to every cold person we have not written to yet."""
    settings = settings_or_default(settings)
    if not available(settings, business_id):
        return 0
    moment = now_utc or datetime.now(timezone.utc)
    with connect(settings.db_path) as db:
        business = db.execute('SELECT * FROM businesses WHERE id=?', (business_id,)).fetchone()
        if not business:
            raise ValueError('Unknown business')
        business = dict(business)
        people = [dict(row) for row in db.execute(
            "SELECT * FROM people WHERE business_id=? AND stage='cold' AND id NOT IN "
            "(SELECT person_id FROM messages WHERE direction='out') ORDER BY created_at,id", (business_id,))]
    send = send or default_send(settings, business)
    sent = 0
    for person in people:
        if not people_card.real_email(person.get('email')):
            continue  # a person with a phone and no email is never contacted
        allowed, reason = guards.can_send(business_id, person['email'], moment, settings=settings)
        if not allowed:
            with connect(settings.db_path) as db:
                db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                           (business_id, person['id'], 'send_blocked', reason, now()))
            if reason in {'outreach_paused', 'mailbox_not_configured', 'postal_address_required',
                          'base_url_required', 'daily_cap', 'trial_cap', 'ai_key_required', 'unknown_business'}:
                break  # a business-wide block stops the run; quiet hours differ per recipient
            continue
        letter = welcome_letter(business, person)
        if letter is None and not usable_pain(person['pain']):
            # No owner-written welcome email and nothing concrete to open
            # with: a generic "I wrote because of what your team is working
            # on" first touch reads as spam, not outreach. Skip rather than
            # send it.
            with connect(settings.db_path) as db:
                db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                           (business_id, person['id'], 'send_blocked', 'first_letter_skipped_no_pain', now()))
            continue
        letter = letter or first_letter(business, person)
        if not letter:
            with connect(settings.db_path) as db:
                db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                           (business_id, person['id'], 'send_blocked', 'unsafe_pain', now()))
            continue
        subject, body = letter
        if deliver(settings, business, person, subject, body, GREET, send=send, now_utc=moment):
            sent += 1
    return sent


# --- replies ----------------------------------------------------------------

def read_cursor(settings, business_id):
    """The stored IMAP read position, for callers that only need the UID."""
    with connect(settings.db_path) as db:
        row = db.execute('SELECT imap_last_uid FROM businesses WHERE id=?', (business_id,)).fetchone()
    return row['imap_last_uid'] if row else None


def write_cursor(settings, business_id, uid, uidvalidity, generation=None):
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET imap_last_uid=?,imap_uidvalidity=? WHERE id=?'
                   + (' AND mailbox_generation=?' if generation is not None else ''),
                   (uid, uidvalidity, business_id, generation) if generation is not None else (uid, uidvalidity, business_id))


def write_gmail_cursor(settings, business_id, history_id, generation=None):
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET gmail_history_id=? WHERE id=?'
                   + (' AND mailbox_generation=?' if generation is not None else ''),
                   (str(history_id), business_id, generation) if generation is not None else (str(history_id), business_id))


def write_outlook_cursor(settings, business_id, cursor, generation=None):
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET outlook_cursor=? WHERE id=?'
                   + (' AND mailbox_generation=?' if generation is not None else ''),
                   (str(cursor), business_id, generation) if generation is not None else (str(cursor), business_id))


def match_person(db, business_id, message):
    """Threading first, sender address second. Never creates a person: cycle 1 owns that."""
    thread = [token for token in (message['in_reply_to'] + ' ' + message['references']).split() if token]
    for token in reversed(thread):
        row = db.execute('SELECT p.* FROM people p JOIN messages m ON m.person_id=p.id '
                         'WHERE p.business_id=? AND m.smtp_message_id=?', (business_id, token)).fetchone()
        if row:
            return dict(row)
    row = db.execute('SELECT * FROM people WHERE business_id=? AND lower(email)=?',
                     (business_id, message['from'])).fetchone()
    return dict(row) if row else None


def poll_replies(business_id: str, *, settings=None, send=None, fetch=None, llm=None, now_utc=None) -> int:
    """Read the mailbox, store replies, answer each one once. Returns inbound count.

    Every poll also retries older inbound messages that never got an answer --
    blocked earlier by quiet hours, the reply cap, or any other guard -- so a
    reply waits for its own allowed window instead of being lost once the IMAP
    cursor moves past it.
    """
    settings = settings_or_default(settings)
    moment = now_utc or datetime.now(timezone.utc)
    with connect(settings.db_path) as db:
        row = db.execute('SELECT * FROM businesses WHERE id=?', (business_id,)).fetchone()
    if not row:
        raise ValueError('Unknown business')
    business = dict(row)
    if gmail.needs_reconnect(business) or outlook.needs_reconnect(business):
        return 0
    use_gmail = gmail.is_connected(business)
    use_outlook = not use_gmail and outlook.is_connected(business)
    if not (use_gmail or use_outlook) and not (business['imap_host'] and business['imap_user'] and business['imap_password_enc']):
        return 0
    send = send or default_send(settings, business)

    def gmail_fetch(target, last_uid, last_uidvalidity=None):
        items, newest = gmail.fetch_messages(settings, business, last_uid)
        return items, newest, None

    def outlook_fetch(target, last_cursor, last_uidvalidity=None):
        items, newest = outlook.fetch_messages(settings, business, last_cursor)
        return items, newest, None

    fetch = fetch or (gmail_fetch if use_gmail else outlook_fetch if use_outlook else imap_fetch)
    last_uid, last_uidvalidity = business['imap_last_uid'], business['imap_uidvalidity']
    last_history = business['gmail_history_id']
    last_outlook = business['outlook_cursor']
    try:
        if use_gmail:
            messages, newest, uidvalidity = fetch(mailbox(settings, business, 'gmail'), last_history, None)
        elif use_outlook:
            messages, newest, uidvalidity = fetch(mailbox(settings, business, 'outlook'), last_outlook, None)
        else:
            messages, newest, uidvalidity = fetch(mailbox(settings, business, 'imap'), last_uid, last_uidvalidity)
    except gmail.GmailAuthError:
        gmail.mark_reconnect_needed(settings, business)
        return 0
    except outlook.OutlookAuthError:
        outlook.mark_reconnect_needed(settings, business)
        return 0
    cursor = last_uid if messages else newest
    own = gmail.from_address(business).lower()
    received, failed = 0, False
    for message in messages:
        try:
            if handle_reply(settings, business, message, own, send=send, llm=llm, now_utc=moment):
                received += 1
        except Exception:
            failed = True
            break  # retried on the next sweep; the cursor is not advanced past it
        cursor = message['uid']
    if use_gmail:
        if not failed and newest is not None and str(newest) != str(last_history or ''):
            write_gmail_cursor(settings, business_id, newest, business['mailbox_generation'])
    elif use_outlook:
        # On a failed message the cursor stays put; handle_reply's Message-ID check
        # keeps the re-read from answering anything twice.
        if not failed and newest and str(newest) != str(last_outlook or ''):
            write_outlook_cursor(settings, business_id, newest, business['mailbox_generation'])
    elif cursor is not None and (cursor != last_uid or uidvalidity != last_uidvalidity):
        write_cursor(settings, business_id, cursor, uidvalidity, business['mailbox_generation'])
    answer_pending_replies(settings, business, send=send, llm=llm, now_utc=moment)
    return received


def handle_reply(settings, business, message, own_address, *, send, llm=None, now_utc=None):
    """Store one inbound email once. Opt-out and hostility close the thread
    right away (no SMTP needed, so no guard can delay them); everything else
    is handed to attempt_reply, and left for answer_pending_replies to retry
    if a guard blocks it this time."""
    business_id = business['id']
    sender = message['from']
    if not sender or sender == own_address or message['automatic']:
        return False
    text = reply_text(message['text'])
    if not text:
        return False
    with connect(settings.db_path) as db:
        person = match_person(db, business_id, message)
        if not person:
            return False  # not someone cycle 2 wrote to: the inbox is left alone
        if db.execute('SELECT 1 FROM messages WHERE person_id=? AND smtp_message_id=?',
                      (person['id'], message['message_id'])).fetchone():
            return False
        db.execute('INSERT INTO messages(id,person_id,direction,subject,body,smtp_message_id,gmail_thread_id,web_link,created_at)'
                   " VALUES (?,?,'in',?,?,?,?,?,?)",
                   (str(uuid4()), person['id'], message['subject'], text, message['message_id'],
                    message.get('gmail_thread_id'), message.get('web_link'), now()))
        db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                   (business_id, person['id'], 'inbound', '', now()))
        db.execute('UPDATE people SET updated_at=? WHERE id=?', (now(), person['id']))
    if is_opt_out(text) or HOSTILE.search(text[:500]):
        return stop_contact(settings, business_id, person, 'reply_opt_out')
    if person['stage'] in {'done', 'lost'}:
        return True  # shown on the card, not answered
    person = people_card.capture(settings, business, person, text, llm=llm)
    references = ' '.join(part for part in (message['references'], message['message_id']) if part)
    attempt_reply(settings, business, person, in_reply_to=message['message_id'], references=references,
                 subject=message['subject'], text=text, send=send, llm=llm, now_utc=now_utc,
                 thread_id=message.get('gmail_thread_id'))
    return True


def next_reply(business, person, message_row, *, llm=None, settings=None, strict=False, google=None, now_utc=None):
    """Decide and compose one chat reply through the same sales brain. No SMTP.

    A connected calendar offers the same slots and /book/ links as a letter, and
    a reply of 1, 2, or 3 books that slot. With no calendar, booking stays hidden.
    """
    settings = settings_or_default(settings)
    text = message_row.get('body') or ''
    subject = message_row.get('subject') or ''
    with connect(settings.db_path) as db:
        sent_moves = {row[0] for row in db.execute(
            "SELECT move FROM messages WHERE person_id=? AND direction='out' AND move IS NOT NULL",
            (person['id'],))}
        full = calendar.load_business(db, business['id']) or dict(business)
        fresh = db.execute('SELECT * FROM people WHERE id=?', (person['id'],)).fetchone()
        if fresh:
            person = dict(fresh)
        choice = calendar.parse_choice(text)
        if choice and calendar.connected(full):
            gap = booking_gap(settings, person)
            if gap:
                return ASK_DISCOVERY, ask_booking_contact(
                    full, person, text, llm=llm, settings=settings, strict=strict)
            offer = calendar.latest_offer(db, person['id'])
            if offer and 1 <= choice <= len(offer['slots']):
                try:
                    booked = calendar.book(db, full, person, offer['slots'][choice - 1]['token'],
                                           settings=settings, client=google, now=now_utc)
                except calendar.Disconnected:
                    from .notify import calendar_reconnect
                    calendar_reconnect(settings, full['id'])
                    return BOOK_MEETING, _sign(full, CALENDAR_HOLD)
                else:
                    move = MEETING_BOOKED if booked else BOOK_MEETING
                analysis = dict(ANALYSIS_FIELDS)
                if booked and not guest_email(person):
                    return MEETING_BOOKED, _sign(full, meeting_confirmation(full, person, booked))
                return move, compose_reply(
                    full, person, text, analysis, move, llm=llm, settings=settings, google=google,
                    now_utc=now_utc, strict=strict)
    analysis = dict(ANALYSIS_FIELDS)
    if llm is not None or available(settings, business['id']):
        try:
            analysis = analysis_from((llm or llm_api.ask)(
                prompt('sales_analysis.md'),
                json.dumps({'CUSTOMER_CONTENT': text, 'OBSERVED_PAIN': person['pain'],
                            'THREAD_SUBJECT': subject}, ensure_ascii=False),
                schema=ANALYSIS_SCHEMA, purpose='sales_analysis', business_id=business['id']))
        except Exception:
            if strict:
                raise
    if not analysis['wants_meeting'] and WANTS_MEETING.search(text or ''):
        analysis['wants_meeting'] = True
    if analysis['hostile']:
        return END_CONTACT, SAFE_FALLBACK[END_CONTACT]
    move = decide(analysis, sent_moves, full)
    if move == BOOK_MEETING:
        gap = booking_gap(settings, person)
        if gap:
            return ASK_DISCOVERY, ask_booking_contact(
                full, person, text, llm=llm, settings=settings, strict=strict)
    return move, compose_reply(
        full, person, text, analysis, move, llm=llm, settings=settings, google=google,
        now_utc=now_utc, strict=strict)


def attempt_reply(settings, business, person, *, in_reply_to, references, subject, text, send, llm=None, now_utc=None,
                  thread_id=None, google=None):
    """Decide and try to send one reply to one already-stored inbound message.
    Returns True when it went out, False when a guard blocked it (left
    exactly as it was for the next poll's answer_pending_replies to retry)."""
    business_id = business['id']
    if llm is None and not available(settings, business_id):
        return False
    with connect(settings.db_path) as db:
        sent_moves = {row[0] for row in db.execute(
            "SELECT move FROM messages WHERE person_id=? AND direction='out' AND move IS NOT NULL", (person['id'],))}
        full = calendar.load_business(db, business_id) or dict(business)
        choice = calendar.parse_choice(text)
        if choice:
            gap = booking_gap(settings, person)
            if gap:
                return _send_reply(settings, full, person, in_reply_to, references, subject, text,
                                   dict(ANALYSIS_FIELDS), ASK_DISCOVERY, send, llm, now_utc, google, thread_id,
                                   prepared=ask_booking_contact(full, person, text, llm=llm, settings=settings))
        if choice:
            offer = calendar.latest_offer(db, person['id'])
            if offer and 1 <= choice <= len(offer['slots']):
                try:
                    booked = calendar.book(db, full, person, offer['slots'][choice - 1]['token'],
                                           settings=settings, client=google, now=now_utc)
                except calendar.Disconnected:
                    from .notify import calendar_reconnect
                    calendar_reconnect(settings, full['id'])
                    analysis = dict(ANALYSIS_FIELDS)
                    return _send_reply(settings, full, person, in_reply_to, references, subject, text,
                                       analysis, BOOK_MEETING, send, llm, now_utc, google, thread_id)
                else:
                    move = MEETING_BOOKED if booked else BOOK_MEETING
                analysis = dict(ANALYSIS_FIELDS)
                prepared = _sign(full, meeting_confirmation(full, person, booked)) if booked and not guest_email(person) else None
                return _send_reply(settings, full, person, in_reply_to, references, subject, text,
                                   analysis, move, send, llm, now_utc, google, thread_id, prepared=prepared)
    analysis = dict(ANALYSIS_FIELDS)
    if llm is not None or available(settings, business_id):
        try:
            analysis = analysis_from((llm or llm_api.ask)(
                prompt('sales_analysis.md'),
                json.dumps({'CUSTOMER_CONTENT': text, 'OBSERVED_PAIN': person['pain'],
                            'THREAD_SUBJECT': subject}, ensure_ascii=False),
                schema=ANALYSIS_SCHEMA, purpose='sales_analysis', business_id=business['id']))
        except Exception:
            pass  # an unreadable analysis keeps discovery going; it never invents readiness
    if not analysis['wants_meeting'] and WANTS_MEETING.search(text or ''):
        analysis['wants_meeting'] = True
    if analysis['hostile']:
        stop_contact(settings, business_id, person, 'hostile_reply')
        return True  # the thread is closed; there is nothing left to retry
    move = decide(analysis, sent_moves, full)
    prepared = None
    if move == BOOK_MEETING:
        gap = booking_gap(settings, person)
        if gap:
            prepared = ask_booking_contact(full, person, text, llm=llm, settings=settings)
            move = ASK_DISCOVERY
    return _send_reply(settings, full, person, in_reply_to, references, subject, text,
                       analysis, move, send, llm, now_utc, google, thread_id, prepared=prepared)


def _send_reply(settings, business, person, in_reply_to, references, subject, text,
                analysis, move, send, llm, now_utc, google, thread_id=None, prepared=None):
    moment = now_utc or datetime.now(timezone.utc)
    allowed, reason = guards.can_send(business['id'], person['email'], moment, settings=settings, kind='reply')
    if not allowed:
        with connect(settings.db_path) as db:
            db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                       (business['id'], person['id'], 'reply_blocked', reason, now()))
        return False
    reply_subject = (subject or '').strip() or 'Your reply'
    if not reply_subject.casefold().startswith('re:'):
        reply_subject = 'Re: ' + reply_subject
    if prepared is None:
        prepared = compose_reply(business, person, text, analysis, move, llm=llm, settings=settings,
                                 google=google, now_utc=moment)
    if not thread_id:
        with connect(settings.db_path) as db:
            prior = db.execute(
                'SELECT gmail_thread_id FROM messages WHERE person_id=? AND gmail_thread_id IS NOT NULL '
                'ORDER BY created_at DESC,id DESC LIMIT 1', (person['id'],)).fetchone()
        thread_id = prior['gmail_thread_id'] if prior else None
    deliver(settings, business, person, reply_subject[:255], prepared, move, send=send,
            headers={'In-Reply-To': in_reply_to, 'References': references[-900:]}, now_utc=moment,
            thread_id=thread_id)
    return True


def pending_replies(db, business_id):
    """Inbound messages with no matching outbound reply yet, for people still
    worth answering. An 'in' row counts as answered once some 'out' row's
    in_reply_to names its smtp_message_id -- exactly how deliver() threads a
    reply, so a message answered here is never picked up again."""
    return [dict(row) for row in db.execute(
        "SELECT m.* FROM messages m JOIN people p ON p.id=m.person_id "
        "WHERE p.business_id=? AND m.direction='in' AND p.stage NOT IN ('done','lost') "
        "AND m.reply_processed=0 AND m.imported_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM businesses b WHERE b.id=p.business_id "
        "AND julianday(m.created_at)<julianday(b.history_imported_at)) "
        'AND NOT EXISTS (SELECT 1 FROM messages o WHERE o.person_id=m.person_id '
        "AND o.direction='out' AND o.in_reply_to=m.smtp_message_id) "
        'ORDER BY m.created_at,m.id', (business_id,))]


def answer_pending_replies(settings, business, *, send, llm=None, now_utc=None):
    """Retry every inbound message that never got an answer. Runs on every
    poll (see poll_replies), so a reply blocked once by quiet hours or the
    reply cap goes out as soon as its own window allows -- it is never simply
    dropped because the IMAP cursor already moved past it."""
    business_id = business['id']
    with connect(settings.db_path) as db:
        pending = pending_replies(db, business_id)
    answered = 0
    for row in pending:
        with connect(settings.db_path) as db:
            person = db.execute('SELECT * FROM people WHERE id=?', (row['person_id'],)).fetchone()
        if not person:
            continue
        person = dict(person)
        if person['stage'] in {'done', 'lost'}:
            continue  # changed since the query ran, e.g. stopped earlier this same poll
        if attempt_reply(settings, business, person, in_reply_to=row['smtp_message_id'],
                         references=row['smtp_message_id'], subject=row['subject'] or '',
                         text=row['body'], send=send, llm=llm, now_utc=now_utc,
                         thread_id=row.get('gmail_thread_id')):
            answered += 1
    return answered


def stop_contact(settings, business_id, person, reason):
    guards.suppress(settings, business_id, person['email'], reason)
    with connect(settings.db_path) as db:
        db.execute("UPDATE people SET stage='lost',last_move=?,updated_at=? WHERE id=?",
                   (END_CONTACT, now(), person['id']))
        db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                   (business_id, person['id'], 'outreach_stopped', reason, now()))
    return True


def record_payment(business_id: str, person_id: str, source: str, *, settings=None, db=None) -> None:
    """The only path to Done. A click on the payment link is not a payment.

    `db` lets billing.py call this inside the transaction that already holds the
    webhook's BEGIN IMMEDIATE; a second connection would only wait on it.
    """
    def apply(db):
        if not db.execute('SELECT 1 FROM people WHERE business_id=? AND id=?', (business_id, person_id)).fetchone():
            raise ValueError('Unknown person')
        db.execute("UPDATE people SET stage='done',updated_at=? WHERE business_id=? AND id=?",
                   (now(), business_id, person_id))
        db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                   (business_id, person_id, 'payment_recorded', str(source)[:64], now()))

    if db is not None:
        return apply(db)
    with connect(settings_or_default(settings).db_path) as connection:
        return apply(connection)
