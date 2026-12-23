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

from . import billing, calendar, critical, facts, gmail, guards, outlook, people_card, pricing
from . import llm as llm_api
from . import reply_rules, reply_templates
from .db import ROOT, connect, now
from .keys import available
from .reply_rules import (  # noqa: F401 -- re-exported: existing code/tests use outreach.<NAME>
    ANALYSIS_FIELDS, ANSWER_OBJECTION, ANSWER_QUESTION, ASK_DISCOVERY, BOOK_MEETING, CALLBACK_REQUESTED,
    CONFIRM_NEED, CONTACT_GONE, DEFER, DIAGNOSE_OBJECTION, END_CONTACT, FACT_CORRECTION, GREET, HANDOFF,
    HONESTY, MEETING_BOOKED, NURTURE, OFFER, PRESENT_VALUE, REFERRED, WHO_HANDLES, BOUNCE,
    DELIVERABILITY_NOTICE, DOMAIN_OPT_OUT, HOSTILE, LEGAL_OR_SPAM_COMPLAINT, MAILBOX_STALE,
    OPT_OUT_ANYWHERE, OPT_OUT_LINE, PROFANITY, TICKET_OR_RECEIPT, VERIFY_LINK, WANTS_MEETING, is_opt_out,
    follow_up_due_at, format_follow_up_date, resolve_follow_up_date)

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
# Move names, system/stop regexes, WANTS_MEETING and ANALYSIS_FIELDS now live in
# reply_rules.py (the classifier's home) and are imported above.

# A handoff's and a closing's exact wording are server-controlled, as in the old
# validator: these moves are never phrased by the model.
VERBATIM_MOVES = frozenset({HANDOFF, END_CONTACT, MEETING_BOOKED, REFERRED})

# One honest sentence per move. Used when the model is unavailable or writes
# something the validator rejects -- never an improvised answer.
SAFE_FALLBACK = {
    ASK_DISCOVERY: 'Thanks for writing back. What is the part of this that costs you the most time right now?',
    CONFIRM_NEED: 'Thanks — so I have it right: that is the problem you want solved first?',
    PRESENT_VALUE: 'Thanks for the detail. I think this is close to what we do; may I send you the specifics?',
    DIAGNOSE_OBJECTION: 'That is fair. So I answer the right thing: is it the cost, the timing, or the fit?',
    ANSWER_OBJECTION: 'That is a fair point, and I would rather answer it properly than quickly. May I come back to you on it?',
    ANSWER_QUESTION: 'Good question — let me give you a straight answer rather than guess.',
    OFFER: 'Here is what I can put in front of you.',
    NURTURE: 'Understood, and no pressure from me. If this moves up your list later, write back and I will pick it up.',
    END_CONTACT: 'Understood — I will leave it there. Thank you for the reply.',
    HANDOFF: 'Thanks for writing. This deserves a proper answer from a person rather than a quick one from me, '
             'so I am passing it on and someone will come back to you.',
    BOOK_MEETING: 'Here are the next times that work.',
    MEETING_BOOKED: 'You are booked. A calendar invitation is on its way.',
    REFERRED: 'Thank you for pointing me the right way — I will follow up there instead.',
}

MISSING_FACT_REPLY = 'Good question \u2014 let me confirm and get back to you.'
WHO_HANDLES_TEXT = ("Thanks for the reply \u2014 that's not something I handle myself. Could you let me know "
                    "who on your end deals with it, or I'll check with the team and come back to you?")

FIXED_CONTACT_GONE_TEXT = {
    'passed_away': "I'm very sorry for your loss. Thank you for letting us know.",
    'left_company': "Apologies — I'll update our records. Thanks for letting me know.",
    'personal_email': "Apologies — I've removed your address and won't contact you again.",
    'wrong_company': "Apologies for the mix-up — I'll correct our records and won't write again.",
}

def sender_first_name(business):
    name = (business.get('sender_name') or business.get('name') or '').strip()
    return name.split()[0] if name else 'our team'


def honesty_reply(kind, business, person):
    """One true sentence. No model: whatever a prospect asks here, a wrong
    answer is worse than an awkward one."""
    sender = (business.get('sender_name') or business.get('name') or '').strip()
    first = sender_first_name(business)
    if kind == 'how_found':
        source = (person.get('source_url') or '').strip()
        if source == 'owner':
            return 'You were already one of our contacts, so I wrote to introduce us.'
        if source.lower().startswith('http'):
            return 'I came across your company’s website.'
        return 'I came across your company’s own public details while we were researching who to reach out to.'
    if kind == 'who_are_you':
        address = (business.get('postal_address') or '').strip()
        name = (business.get('name') or sender or '').strip()
        return (name + (', ' + address if address else '')).strip() or "I'm writing for the team you heard from."
    # is_bot / real_person / chatgpt: the same one true sentence either way.
    return (f"I'm an AI assistant working for {sender or 'our team'}. "
            f"{first} reads every conversation and is happy to talk directly.")


def defer_confirmation(analysis, business, person, moment):
    local_date = resolve_follow_up_date(analysis.get('follow_up_when'), moment)
    phrase = format_follow_up_date(local_date, moment) if local_date else 'soon'
    return f'Will do — I will write you {phrase}.'


def callback_confirmation(analysis, business, person, moment):
    return f'Thanks — {sender_first_name(business)} will reach out at that time.'


FIXED_REPLIES = {
    CONTACT_GONE: lambda analysis, business, person, moment: FIXED_CONTACT_GONE_TEXT.get(
        analysis.get('contact_gone'), FIXED_CONTACT_GONE_TEXT['left_company']),
    HONESTY: lambda analysis, business, person, moment: honesty_reply(analysis.get('honesty_question'), business, person),
    FACT_CORRECTION: lambda analysis, business, person, moment: (
        "Apologies for the error — thank you for the correction. I have made a note of it."),
    DEFER: defer_confirmation,
    CALLBACK_REQUESTED: callback_confirmation,
    WHO_HANDLES: lambda analysis, business, person, moment: WHO_HANDLES_TEXT,
}

# resolve_follow_up_date/format_follow_up_date/follow_up_due_at now live in
# reply_rules.py (dateutil-backed) and are imported above.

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

# ANALYSIS_FIELDS now lives in reply_rules.py and is imported above: a rule's
# output, never a model's -- there is no more analysis schema to ask a model for.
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
    """One governed move, chosen by rules alone. Precedence is the old
    SalesPolicyEngine's, trimmed to email and narrowed by the owner: a
    person is handed the message only when the client asked for one
    directly (requires_human), a callback was requested with a phone and a
    time (callback_ready), a situation on the owner's own CRITICAL_SITUATIONS
    list matched (critical), or there is no calendar to book a call on
    (asks_call with none connected -- an operational limit, not a judgment
    that the question is unanswerable).

    Everything else that used to fall back to a person -- a fact question
    with nothing to answer it from, anything the rules did not recognize at
    all -- stays ANSWER_QUESTION (or is handled upstream of decide() as an
    unmatched letter): compose_reply resolves the actual wording, falling
    back to a grounded, validated model reply exactly when the chosen
    move's template has no fact to fill it with. decide() itself never
    hands a message to a person for being merely unanswerable.

    The delicate and honesty cases (contact_gone, honesty_question,
    fact_correction, a referral) come first and win outright: fixed,
    model-free replies, whatever else the message also says. A concrete
    follow_up_when outranks an objection too: "call me back after the
    holidays" names a timing objection as far as the rules are concerned,
    but an actual date to come back to is the client telling us what to do
    with the timing, not something to argue with.
    """
    if analysis.get('contact_gone'):
        return CONTACT_GONE
    if analysis.get('honesty_question'):
        return HONESTY
    if analysis.get('fact_correction'):
        return FACT_CORRECTION
    if analysis.get('not_my_department'):
        return WHO_HANDLES
    if analysis.get('referral_email'):
        return REFERRED
    if analysis.get('callback_ready'):
        return CALLBACK_REQUESTED
    if analysis.get('critical') or analysis.get('requires_human'):
        return HANDOFF
    if analysis.get('asks_call'):
        return BOOK_MEETING if calendar.connected(business) and BOOK_MEETING not in sent_moves else HANDOFF
    if analysis.get('question'):
        return ANSWER_QUESTION
    if analysis.get('follow_up_when'):
        return DEFER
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
    if OFFER not in sent_moves and (analysis['ready'] or analysis.get('asks_price')) \
            and business['offer_text'] and business['payment_link']:
        return OFFER
    if PRESENT_VALUE not in sent_moves:
        return PRESENT_VALUE
    return NURTURE


def classify_and_decide(settings, business, person, text, sent_moves):
    """One inbound message, turned into an analysis and a move, by rules
    alone -- no model call, here or inside decide(). A stop-worthy letter
    (profanity, a legal threat, plain hostility, an opt-out typed into a
    chat widget rather than caught by handle_reply's own mailbox screening)
    still ends the conversation. A letter nothing recognized at all --
    confidence 0, no rule matched -- skips decide() outright and is logged
    as 'unmatched': ANSWER_QUESTION's template never has a fact for it
    either, so compose_reply falls straight through to a grounded, validated
    model reply rather than guessing at a discovery question that was
    already answered by every earlier letter in the thread.

    Once ASK_DISCOVERY has actually been sent, a plain reply with nothing
    more specific in it (no question, no objection, no date) is itself
    the answer to that question: its own words become `problem` so the
    sales progression can move on to CONFIRM_NEED rather than asking the
    same discovery question forever."""
    if reply_rules.classify_stop(text):
        return dict(ANALYSIS_FIELDS, hostile=True), END_CONTACT
    analysis, confidence, rule = reply_rules.classify_content(text, business=business)
    if settings and business.get('id') and person and person.get('id'):
        log_event(settings, business['id'], person['id'], 'reply_rule', f'{rule}:{confidence}')
    if rule == 'unmatched':
        return analysis, ANSWER_QUESTION
    discovery_done = ASK_DISCOVERY in sent_moves or CONFIRM_NEED in sent_moves
    if not analysis['problem'] and discovery_done and rule in {'short_plain_text', 'positive_ack', 'ready_signal'}:
        snippet = ' '.join((text or '').split())[:140]
        analysis = dict(analysis, problem=snippet, desired_outcome=snippet)
    return analysis, decide(analysis, sent_moves, business)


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


def allowed_facts(business):
    """Everything the model may ever state as fact: the owner's own offer
    wording, plus the plain business details a prospect may ask for directly
    (service area, mailing address, who is writing). Nothing here is
    inferred -- an empty business field is simply left out."""
    parts = []
    if business.get('offer_text'):
        parts.append(business['offer_text'].strip())
    if business.get('service_area'):
        parts.append('Service area: ' + business['service_area'].strip())
    if business.get('postal_address'):
        parts.append('Address: ' + business['postal_address'].strip())
    name = (business.get('sender_name') or business.get('name') or '').strip()
    if name:
        parts.append('Sender: ' + name)
    return '\n'.join(parts)


def price_answerable(business):
    """True when there is something real to quote from -- a configured price
    rule, or a number already written into the owner's own offer text."""
    return pricing.load_rule(business) is not None or bool(re.search(r'[$€£]', business.get('offer_text') or ''))


def price_facts_line(business, inbound):
    """Code computes the quote; this is the one line the model may quote
    verbatim. Never a number the message itself did not give the inputs for."""
    ok, result = pricing.quote(business, inbound)
    if ok:
        return pricing.quote_facts(result)
    rule = pricing.load_rule(business)
    return pricing.missing_facts(result, rule.get('unit', '') if rule else '')


def move_rotation_index(settings, person_id, move):
    """How many times this move has already gone out to this person -- the
    next template variant for them, with no new column to track it."""
    if not settings or not person_id:
        return 0
    with connect(settings.db_path) as db:
        row = db.execute(
            "SELECT count(*) AS n FROM messages WHERE person_id=? AND direction='out' AND move=?",
            (person_id, move)).fetchone()
    return row['n'] if row else 0


def model_fallback_reply(business, person, inbound, analysis, move, facts, *, llm=None, settings=None, strict=False):
    """The one place the model still writes a customer-facing sentence: a
    letter the rules did not recognize, or a move whose template had no
    company fact to fill it with. Grounded in `facts` only (the business's
    own fields plus, for a price question, the already-computed quote line),
    never a guess -- validate() is still the final boundary, same as before."""
    text = ''
    if llm is not None or available(settings or load(), business['id']):
        try:
            answer = (llm or llm_api.ask)(
                prompt('reply_fallback.md'),
                json.dumps({'ALLOWED_FACTS': facts, 'PROSPECT_NAME': usable_person_name(person.get('name')) or '',
                            'SELLER': business.get('sender_name') or business.get('name') or '',
                            'CUSTOMER_CONTENT': (inbound or '')[:TEXT_LIMIT]}, ensure_ascii=False),
                schema=REPLY_SCHEMA, purpose='sales_reply_fallback', business_id=business['id'])
            if isinstance(answer, dict):
                text = str(answer.get('body') or '')
        except Exception:
            if strict:
                raise
            text = ''
    ok, _ = validate(text, move, facts)
    return text.strip() if ok else SAFE_FALLBACK.get(move, SAFE_FALLBACK[ASK_DISCOVERY])


_FACTS_ON_BUSINESS = {'pricing', 'service_area'}


def question_fact_category(analysis):
    """Which fact category this ANSWER_QUESTION is about, or '' when nothing
    here recognized one at all -- the one case still left to the model."""
    if analysis.get('asks_price'):
        return 'pricing'
    if analysis.get('asks_area'):
        return 'service_area'
    return analysis.get('asks_category') or ''


def answer_question_from_facts(settings, business, person, analysis):
    """Reached only once reply_templates.render() already found no company
    fact for this ANSWER_QUESTION (a price/area question with price_rule or
    service_area unset, or a question in one of the uploaded-materials
    categories). A category company_facts actually has an answer for is
    answered from it, verbatim, no model; one it does not is the fixed
    MISSING_FACT_REPLY, logged so the owner sees the gap in Settings. None
    only when the question matched no fact category at all."""
    category = question_fact_category(analysis)
    if not category:
        return None
    fact = None if category in _FACTS_ON_BUSINESS else facts.fact_for_category(
        settings, business.get('id'), category) if settings else None
    if fact:
        return fact
    if settings and business.get('id'):
        facts.log_missing(settings, business['id'], (person or {}).get('id'), category)
    return MISSING_FACT_REPLY


def compose_reply(business, person, inbound, analysis, move, *, llm=None, settings=None, google=None, now_utc=None, strict=False):
    """Phrase the decided move. Rules and templates first, always -- the
    model writes a word of this only when compose_reply itself decides
    there is no company fact to answer from (see model_fallback_reply)."""
    analysis = analysis or {}
    moment = now_utc or datetime.now(timezone.utc)
    if move in VERBATIM_MOVES:
        body = SAFE_FALLBACK[move]
        return _sign(business, _with_slots(body, move, business, person, settings, google, now_utc))
    if move in FIXED_REPLIES:
        # No model call at all: the delicate cases, honesty, a correction, or a
        # promised follow-up date are server-controlled wording, the same
        # discipline as a handoff or a close.
        return _sign(business, FIXED_REPLIES[move](analysis, business, person, moment))
    allowed = allowed_facts(business)
    price_line = ''
    if move == ANSWER_QUESTION and analysis.get('asks_price'):
        price_line = price_facts_line(business, inbound)
        allowed = (allowed + '\n' + price_line).strip()
    rotation = move_rotation_index(settings, (person or {}).get('id'), move)
    body = reply_templates.render(move, analysis, business, person, rotation, price_line=price_line)
    if body is None and move == ANSWER_QUESTION:
        body = answer_question_from_facts(settings, business, person, analysis)
    if body is None:
        if settings and business.get('id') and person and person.get('id'):
            log_event(settings, business['id'], person['id'], 'model_fallback', move)
        body = model_fallback_reply(business, person, inbound, analysis, move, allowed,
                                     llm=llm, settings=settings, strict=strict)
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
    """Ask for one way to reach them. No times and no links until any contact
    exists. Always the same server wording -- there is nothing here for a
    model to decide: one honest ask, every time."""
    return _sign(business, BOTH_ASK)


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
        if len(slots) == 1 and 'link' in slots[0]:
            return body + '\n\n' + slots[0]['label'] + '\n' + slots[0]['link']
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
        referral_note = (person.get('referral_note') or '').strip()
        if referral_note:
            # Whichever opening the letter chose, a referral leads with who sent us instead.
            body = referral_note + '\n\n' + body
        if deliver(settings, business, person, subject, body, GREET, send=send, now_utc=moment):
            sent += 1
    return sent


def send_due_follow_ups(business_id: str, *, settings=None, send=None, now_utc=None) -> int:
    """One short nurture note for every follow_ups row whose date has arrived.
    This is the only thing that writes to a person while guards.follow_up_pending
    is true for them -- because by the time this runs, it no longer is."""
    settings = settings_or_default(settings)
    moment = now_utc or datetime.now(timezone.utc)
    with connect(settings.db_path) as db:
        business = db.execute('SELECT * FROM businesses WHERE id=?', (business_id,)).fetchone()
        if not business:
            raise ValueError('Unknown business')
        business = dict(business)
        due = [dict(row) for row in db.execute(
            "SELECT f.* FROM follow_ups f JOIN people p ON p.id=f.person_id "
            "WHERE f.business_id=? AND f.sent_at IS NULL AND f.due_at<=? AND p.stage NOT IN ('done','lost')",
            (business_id, moment.isoformat()))]
    send = send or default_send(settings, business)
    sent = 0
    for row in due:
        with connect(settings.db_path) as db:
            person = db.execute('SELECT * FROM people WHERE id=?', (row['person_id'],)).fetchone()
        if not person:
            with connect(settings.db_path) as db:
                db.execute('UPDATE follow_ups SET sent_at=? WHERE id=?', (now(), row['id']))
            continue
        person = dict(person)
        allowed, reason = guards.can_send(business_id, person['email'], moment, settings=settings, kind='reply')
        if not allowed:
            log_event(settings, business_id, person['id'], 'reply_blocked', reason)
            continue  # retried on a later tick; the row stays pending
        with connect(settings.db_path) as db:
            prior = db.execute(
                "SELECT smtp_message_id,gmail_thread_id FROM messages WHERE person_id=? ORDER BY created_at DESC LIMIT 1",
                (person['id'],)).fetchone()
        body = _sign(business, 'Following up as promised — is this still worth a quick look on your side?')
        headers = {'In-Reply-To': prior['smtp_message_id']} if prior and prior['smtp_message_id'] else {}
        delivered = deliver(settings, business, person, 'Re: following up', body, NURTURE, send=send,
                            headers=headers, now_utc=moment, thread_id=prior['gmail_thread_id'] if prior else None)
        with connect(settings.db_path) as db:
            db.execute('UPDATE follow_ups SET sent_at=? WHERE id=?', (now(), row['id']))
        if delivered:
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
    """Store one inbound email once, then route it.

    Order matters and nothing below it is reached once a row matches:
    a mail SYSTEM's own notice (a bounce, a stale mailbox, a filter's spam
    flag, a ticket or read receipt, a sender-verification link) is never
    answered and never counted as the lead saying no; profanity and a legal
    threat or filed spam complaint stop-list the address (the latter also
    tells the owner) with no reply either way; an ordinary opt-out closes the
    thread the same way. Only what is left is handed to attempt_reply, and
    left for answer_pending_replies to retry if a guard blocks it this time.
    """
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
        inbound_id = str(uuid4())
        db.execute('INSERT INTO messages(id,person_id,direction,subject,body,smtp_message_id,gmail_thread_id,web_link,created_at)'
                   " VALUES (?,?,'in',?,?,?,?,?,?)",
                   (inbound_id, person['id'], message['subject'], text, message['message_id'],
                    message.get('gmail_thread_id'), message.get('web_link'), now()))
        db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                   (business_id, person['id'], 'inbound', '', now()))
        db.execute('UPDATE people SET updated_at=? WHERE id=?', (now(), person['id']))

    def mark_processed():
        # None of the branches below send a reply, and most leave the person's
        # stage untouched -- without this, answer_pending_replies would retry
        # this very message on the next line of this same poll.
        with connect(settings.db_path) as db:
            db.execute('UPDATE messages SET reply_processed=1 WHERE id=?', (inbound_id,))

    window = text[:500]
    if BOUNCE.search(window):
        mark_email_status(settings, person['id'], 'invalid')
        log_event(settings, business_id, person['id'], 'email_invalid', 'bounce')
        mark_processed()
        return True
    if MAILBOX_STALE.search(window):
        mark_email_status(settings, person['id'], 'stale')
        log_event(settings, business_id, person['id'], 'email_invalid', 'mailbox_stale')
        mark_processed()
        return True
    if DELIVERABILITY_NOTICE.search(window):
        log_event(settings, business_id, person['id'], 'deliverability_notice', window[:200])
        from . import notify
        notify.deliverability_notice(settings, business, text)
        mark_processed()
        return True
    if TICKET_OR_RECEIPT.search(window):
        log_event(settings, business_id, person['id'], 'auto_notice_ignored', '')
        mark_processed()
        return True
    if VERIFY_LINK.search(window):
        from . import notify
        notify.handoff(settings, business, person, dict(ANALYSIS_FIELDS), text)
        mark_processed()
        return True
    if PROFANITY.search(window):
        return stop_contact(settings, business_id, person, 'profanity')
    if LEGAL_OR_SPAM_COMPLAINT.search(window):
        from . import notify
        stop_contact(settings, business_id, person, 'legal_or_spam_complaint')
        notify.handoff(settings, business, person, dict(ANALYSIS_FIELDS), text)
        return True
    if is_opt_out(text):
        if DOMAIN_OPT_OUT.search(window):
            guards.stop_domain(settings, business_id, domain_of(person['email']), 'domain_opt_out')
        return stop_contact(settings, business_id, person, 'reply_opt_out')
    if HOSTILE.search(window):
        return stop_contact(settings, business_id, person, 'hostile_reply')
    if person['stage'] in {'done', 'lost'}:
        return True  # shown on the card, not answered
    cancel_pending_follow_up(settings, business_id, person['id'])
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
        # The last thing sent was ask_booking_contact's own fixed wording (the
        # only reason it is ever sent) and the contact gap it was asking about
        # is gone now -- whatever this reply says, it is time to offer slots,
        # not to run it back through discovery.
        if (calendar.connected(full) and BOOK_MEETING not in sent_moves and not booking_gap(settings, person)):
            last_out = db.execute(
                "SELECT body FROM messages WHERE person_id=? AND direction='out' ORDER BY created_at DESC,id DESC LIMIT 1",
                (person['id'],)).fetchone()
            if last_out and BOTH_ASK in (last_out['body'] or ''):
                return BOOK_MEETING, compose_reply(
                    full, person, text, dict(ANALYSIS_FIELDS, wants_meeting=True), BOOK_MEETING,
                    llm=llm, settings=settings, google=google, now_utc=now_utc, strict=strict)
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
    analysis, move = classify_and_decide(settings, full, person, text, sent_moves)
    if move == BOOK_MEETING:
        gap = booking_gap(settings, person)
        if gap:
            return ASK_DISCOVERY, ask_booking_contact(
                full, person, text, llm=llm, settings=settings, strict=strict)
    body = compose_reply(full, person, text, analysis, move, llm=llm, settings=settings, google=google,
                         now_utc=now_utc, strict=strict)
    # After composing, never before: a personal-email apology or a domain
    # stop-list must still be the thing that goes out, not something the
    # suppression it creates blocks first.
    apply_move_effects(settings, full, person, analysis, move, text, now_utc)
    return move, body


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
        if (calendar.connected(full) and BOOK_MEETING not in sent_moves and not booking_gap(settings, person)):
            last_out = db.execute(
                "SELECT body FROM messages WHERE person_id=? AND direction='out' ORDER BY created_at DESC,id DESC LIMIT 1",
                (person['id'],)).fetchone()
            if last_out and BOTH_ASK in (last_out['body'] or ''):
                return _send_reply(settings, full, person, in_reply_to, references, subject, text,
                                   dict(ANALYSIS_FIELDS, wants_meeting=True), BOOK_MEETING, send, llm, now_utc,
                                   google, thread_id)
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
    analysis, move = classify_and_decide(settings, full, person, text, sent_moves)
    if move == END_CONTACT:
        stop_contact(settings, business_id, person, 'hostile_reply')
        return True  # the thread is closed; there is nothing left to retry
    prepared = None
    if move == BOOK_MEETING:
        gap = booking_gap(settings, person)
        if gap:
            prepared = ask_booking_contact(full, person, text, llm=llm, settings=settings)
            move = ASK_DISCOVERY
    sent = _send_reply(settings, full, person, in_reply_to, references, subject, text,
                       analysis, move, send, llm, now_utc, google, thread_id, prepared=prepared)
    # After the send is attempted, never before: a personal-email apology or a
    # domain stop-list must still be the thing that goes out, not something
    # the suppression it creates blocks first. Each effect is safe to apply
    # even when the send itself was blocked by an unrelated guard -- the next
    # answer_pending_replies retry would reach the same, idempotent result.
    apply_move_effects(settings, full, person, analysis, move, text, now_utc)
    return sent


def _send_reply(settings, business, person, in_reply_to, references, subject, text,
                analysis, move, send, llm, now_utc, google, thread_id=None, prepared=None):
    moment = now_utc or datetime.now(timezone.utc)
    allowed, reason = guards.can_send(business['id'], person['email'], moment, settings=settings, kind='reply')
    if not allowed:
        with connect(settings.db_path) as db:
            db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                       (business['id'], person['id'], 'reply_blocked', reason, now()))
        return False
    if move != DEFER and guards.follow_up_pending(settings, person['id'], moment):
        # A date to write back was already promised: nothing else goes to this
        # person until send_due_follow_ups reaches it (the DEFER confirmation
        # itself is exempt -- it is what created the pending row).
        with connect(settings.db_path) as db:
            db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                       (business['id'], person['id'], 'reply_blocked', 'follow_up_pending', now()))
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


def domain_of(email):
    return (email or '').strip().lower().rsplit('@', 1)[-1]


def log_event(settings, business_id, person_id, event, detail):
    with connect(settings.db_path) as db:
        db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                   (business_id, person_id, event, str(detail)[:500], now()))


def mark_email_status(settings, person_id, status):
    """'invalid' (a bounce: this address does not exist) or 'stale' (a mailbox
    nobody reads any more). Never 'lost' and never suppressed -- a dead
    address is not the lead saying no, just a reason to find another way in."""
    with connect(settings.db_path) as db:
        db.execute('UPDATE people SET email_status=?,updated_at=? WHERE id=?', (status, now(), person_id))


def deactivate_person(settings, person_id, reason, *, move=None):
    """Lost, for good -- left the company, passed away, the wrong company, or
    pointed us at someone else. The same stage guard that already keeps
    handle_reply and attempt_reply from writing to 'lost'/'done' people
    covers every one of these without a separate check anywhere else."""
    with connect(settings.db_path) as db:
        row = db.execute('SELECT business_id FROM people WHERE id=?', (person_id,)).fetchone()
        db.execute("UPDATE people SET stage='lost',last_move=?,updated_at=? WHERE id=?",
                   (move or reason, now(), person_id))
        if row:
            db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                       (row['business_id'], person_id, 'contact_deactivated', reason[:64], now()))


def create_referral(settings, business, person, analysis, *, now_utc=None):
    """A referral names someone else to write to instead. Returns the new
    person dict, or None when there is no real mailbox to write to, or they
    are already a contact. The first letter to them is referral-aware (see
    send_first_letters); nothing is sent from here."""
    email = people_card.real_email(analysis.get('referral_email'))
    if not email:
        return None
    moment = now_utc or datetime.now(timezone.utc)
    stamp = moment.isoformat()
    referrer_label = (analysis.get('referral_name') or '').strip() or usable_person_name(person.get('name')) or 'A colleague'
    with connect(settings.db_path) as db:
        existing = db.execute('SELECT * FROM people WHERE business_id=? AND lower(email)=?',
                              (business['id'], email)).fetchone()
        if existing:
            return dict(existing)
        new_id = str(uuid4())
        db.execute(
            "INSERT INTO people(id,business_id,name,email,company,website,us_state,segment,pain,evidence_quote,"
            "source_url,stage,referral_of,referral_note,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,'cold',?,?,?,?)",
            (new_id, business['id'], (analysis.get('referral_name') or '').strip()[:120], email,
             person.get('company'), person.get('website'), person.get('us_state'), person.get('segment'),
             person.get('pain') or '', person.get('evidence_quote') or '', 'referral:' + person['id'],
             person['id'], referrer_label + ' suggested I reach out.', stamp, stamp))
        db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                   (business['id'], person['id'], 'referral_created', new_id, now()))
        row = db.execute('SELECT * FROM people WHERE id=?', (new_id,)).fetchone()
    return dict(row)


def cancel_pending_follow_up(settings, business_id, person_id):
    """A new reply means the client re-engaged before the date they asked us
    to wait for: the pending nurture note no longer applies, and the agent
    goes back to answering them normally instead of staying silent for it."""
    with connect(settings.db_path) as db:
        row = db.execute('SELECT id FROM follow_ups WHERE person_id=? AND sent_at IS NULL', (person_id,)).fetchone()
        if not row:
            return
        db.execute('DELETE FROM follow_ups WHERE id=?', (row['id'],))
        db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                   (business_id, person_id, 'follow_up_cancelled', '', now()))


def schedule_follow_up(settings, business, person, analysis, now_utc):
    """One pending row: guards.follow_up_pending keeps everything else from
    writing to this person until send_due_follow_ups reaches its due_at. A
    retried attempt_reply (answer_pending_replies) must not stack a second
    reminder on top of one already pending."""
    moment = now_utc or datetime.now(timezone.utc)
    due_at = follow_up_due_at(analysis.get('follow_up_when'), person, moment)
    if not due_at or guards.follow_up_pending(settings, person['id'], moment):
        return None
    follow_up_id = str(uuid4())
    with connect(settings.db_path) as db:
        db.execute('INSERT INTO follow_ups(id,business_id,person_id,due_at,reason,created_at) VALUES (?,?,?,?,?,?)',
                   (follow_up_id, business['id'], person['id'], due_at.isoformat(),
                    (analysis.get('follow_up_when') or '')[:200], now()))
    return follow_up_id


def apply_move_effects(settings, business, person, analysis, move, text, now_utc):
    """Side effects a move's decision requires beyond its wording: deactivating
    a contact, creating a referral, scheduling a follow-up, or telling the
    owner. Called once per decided move, right after decide()."""
    if move == CONTACT_GONE:
        deactivate_person(settings, person['id'], analysis.get('contact_gone') or 'contact_gone', move=move)
        if analysis.get('contact_gone') == 'personal_email':
            guards.suppress(settings, business['id'], person['email'], 'personal_email')
    elif move == REFERRED:
        create_referral(settings, business, person, analysis, now_utc=now_utc)
        deactivate_person(settings, person['id'], 'referred', move=move)
    elif move == FACT_CORRECTION:
        log_event(settings, business['id'], person['id'], 'fact_correction', '')
    elif move == DEFER:
        schedule_follow_up(settings, business, person, analysis, now_utc)
    elif move in (HANDOFF, CALLBACK_REQUESTED):
        from . import notify
        notify.handoff(settings, business, person, analysis, text)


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
