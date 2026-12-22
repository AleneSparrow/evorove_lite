"""Classify one inbound reply by words and patterns, with no model call.

Two layers:
- classify_system / classify_stop: mail that is never answered at all (a
  bounce, an auto-reply the transport itself already flagged, a mail filter's
  notice, a ticket or read receipt, a sender-verification link) or that ends
  the conversation outright (an opt-out, profanity, a legal or spam
  complaint, plain hostility).
- classify_content: everything that gets an actual reply. Returns the same
  ANALYSIS_FIELDS shape the old model-written analysis step used to return,
  a confidence, and the rule name that fired, so outreach.py's decide() does
  not have to change how it reads an analysis.

Confidence is not a probability: it is "did a specific, named rule fire, or
is this the no-signal-found default". A low-confidence content result means
outreach.py should not trust problem/desired_outcome/question/objection as
meaningful and should let the model read the letter itself instead -- never
to decide the move, only to write a grounded reply to an unrecognized one.
"""
import re
from datetime import date, datetime, time as _time, timedelta, timezone

from dateutil.relativedelta import FR, MO, SA, SU, TH, TU, WE, relativedelta

from . import critical, guards

# --- moves -------------------------------------------------------------------
# The one place these move names are defined; outreach.py imports them from
# here so decide() and compose_reply() never drift from what rules produce.
GREET, ASK_DISCOVERY, CONFIRM_NEED, PRESENT_VALUE = 'greet', 'ask_discovery', 'confirm_need', 'present_value'
DIAGNOSE_OBJECTION, ANSWER_OBJECTION = 'diagnose_objection', 'answer_objection'
OFFER, NURTURE, END_CONTACT, HANDOFF = 'offer', 'nurture', 'end_contact', 'handoff'
BOOK_MEETING, MEETING_BOOKED = 'book_meeting', 'meeting_booked'
ANSWER_QUESTION = 'answer_question'
DEFER = 'defer'
REFERRED = 'referred'
CONTACT_GONE = 'contact_gone'
HONESTY = 'honesty'
FACT_CORRECTION = 'fact_correction'
CALLBACK_REQUESTED = 'callback_requested'
WHO_HANDLES = 'who_handles'

ANALYSIS_FIELDS = {
    'problem': '', 'desired_outcome': '', 'objection': '', 'objection_cause': '',
    'ready': False, 'hostile': False, 'requires_human': False, 'wants_meeting': False,
    'question': False, 'asks_price': False, 'asks_area': False, 'asks_call': False,
    'asks_category': '', 'callback_ready': False, 'follow_up_when': '', 'referral_name': '',
    'referral_email': '', 'contact_gone': '', 'honesty_question': '', 'fact_correction': False,
    'critical': '', 'not_my_department': False,
}

# --- mail that is never answered ---------------------------------------------

BOUNCE = re.compile(
    r'mailer-daemon|postmaster|mail delivery subsystem|undeliverable|'
    r'delivery status notification|address not found', re.IGNORECASE)
MAILBOX_STALE = re.compile(r'(?:this )?mailbox is no longer (?:being )?monitored', re.IGNORECASE)
DELIVERABILITY_NOTICE = re.compile(
    r'flagged as spam by our filter|quarantined|message was blocked|blocked by (our|the) filter', re.IGNORECASE)
TICKET_OR_RECEIPT = re.compile(
    r'ticket #?\d+ has been created|a ticket has been created|^read receipt:|'
    r'disposition-notification|your message was read\b', re.IGNORECASE)
VERIFY_LINK = re.compile(r'complete (this |the )?verification to deliver|verify (your|the) sender', re.IGNORECASE)

SYSTEM_RULES = (
    ('bounce', BOUNCE), ('mailbox_stale', MAILBOX_STALE),
    ('deliverability_notice', DELIVERABILITY_NOTICE),
    ('ticket_or_receipt', TICKET_OR_RECEIPT), ('verify_link', VERIFY_LINK),
)


def classify_system(text):
    """One of SYSTEM_RULES' names, or None. Checked before anything else: none
    of these are a reply from the lead, so nothing past this is reached."""
    window = (text or '')[:500]
    for name, pattern in SYSTEM_RULES:
        if pattern.search(window):
            return name
    return None


# --- mail that ends the conversation ------------------------------------------

OPT_OUT_LINE = frozenset({'no', 'no thanks', 'no thank you', 'nope', 'stop', 'unsubscribe', 'remove',
                          'remove me', 'please remove me', 'not interested', 'no interest'})
OPT_OUT_ANYWHERE = re.compile(
    r'\b(unsubscribe|remove me|take me off|take us off|stop (emailing|contacting|writing|sending)|'
    r'stop contacting our company|'
    r"do not (email|contact)|don'?t (email|contact)|don'?t contact (anyone|us)\b|"
    r'remove (us|our (whole )?company|everyone|all of us)\b|not interested)\b', re.IGNORECASE)
DOMAIN_OPT_OUT = re.compile(
    r'remove (us|our (whole )?company|everyone|all of us)\b|take us off\b|'
    r"don'?t contact (anyone|us)\b|stop contacting our company\b", re.IGNORECASE)
HOSTILE = re.compile(r'\b(scam\w*|harass\w*|rude)\b', re.IGNORECASE)
LEGAL_OR_SPAM_COMPLAINT = re.compile(
    r'\battorney\b|\blawyer\b|\bsue\b|\bftc\b|\bfcc\b|can-?spam|\bthis is spam\b|\breported\b', re.IGNORECASE)
PROFANITY = re.compile(
    r'f[\*#@%]+\s*(ck)?\s*off\b|\bfuck\w*\b|\bf\*\*+\b|\bshit\w*\b|\basshole\w*\b', re.IGNORECASE)


def is_opt_out(text):
    text = text or ''
    first_line = next((line for line in text.split('\n') if line.strip()), '')
    normalized = re.sub(r"[^a-z' ]", '', first_line.casefold()).strip()
    return normalized in OPT_OUT_LINE or bool(OPT_OUT_ANYWHERE.search(text[:500]))


def classify_stop(text):
    """{'kind', 'domain_wide'} for mail that stop-lists the address and ends
    here with no reply, checked in this order: profanity first (abuse is
    never argued with), a legal threat or filed complaint next (stop-listed
    *and* the owner is told), a plain opt-out, then bare hostility. None when
    none of these apply -- the letter gets an actual reply."""
    window = (text or '')[:500]
    if PROFANITY.search(window):
        return {'kind': 'profanity', 'domain_wide': False}
    if LEGAL_OR_SPAM_COMPLAINT.search(window):
        return {'kind': 'legal_or_spam_complaint', 'domain_wide': False}
    if is_opt_out(text):
        return {'kind': 'opt_out', 'domain_wide': bool(DOMAIN_OPT_OUT.search(window))}
    if HOSTILE.search(window):
        return {'kind': 'hostile', 'domain_wide': False}
    return None


# --- content classification ---------------------------------------------------

WANTS_MEETING = re.compile(
    r'\b(set up a call|schedule a call|book (a )?time|book a call|hop on a call|get on a call|'
    r'a quick call|call me|give me a call|meet(ing)?|calendar|zoom|google meet)\b', re.I)
QUESTION_MARK = re.compile(r'\?')
ASKS_PRICE = re.compile(
    r'\b(cost|price|pricing|rate|charge|fee|quote|how much|discount|beat (that|this|it)|less per)\b|[$€£]',
    re.IGNORECASE)
ASKS_AREA = re.compile(
    r'\bdo you (serve|cover)\b|\bserve (our|your|my)?\s*area\b|\bservice area\b|\bcover (our|your|my)?\s*area\b',
    re.IGNORECASE)
READY_SIGNAL = re.compile(
    r'\bvendor (just )?quit\b|\bgood timing\b|\bneed (this|someone) (asap|immediately|right away)\b|'
    r"\byes,? we (might )?need this\b|\bready to (go|start|move forward)\b|"
    r"\blet'?s (do it|move forward|get started)\b|\bsounds great\b", re.IGNORECASE)
HUMAN_REQUEST = re.compile(
    r"\bi don'?t do business over email\b|"
    r"\btalk to (a|an actual) (person|human|manager)\b|\bspeak(ing)? (with|to) (a )?(person|human|manager)\b",
    re.IGNORECASE)
# "I don't handle this" is not a request for a human -- it's the lead naming
# the wrong department. A template asks who does; it is never a handoff.
NOT_MY_DEPARTMENT = re.compile(
    r"\bi don'?t handle this\b|\bthat'?s not (my|something i) (department|area|thing)\b|"
    r"\bwrong (person|department) to ask\b|\bnot my department\b", re.IGNORECASE)

# --- fact categories a question can land in, when the owner has materials
# uploaded for it (settings.html's "Your materials") ---------------------
ASKS_LICENSE = re.compile(r'\b(licen[cs]ed?|insured?|insurance|bonded)\b', re.IGNORECASE)
ASKS_SERVICES_INCLUDED = re.compile(
    r"\bwhat'?s included\b|\bwhat does (that|this|it) include\b|\bincluded in\b|"
    r'\bwhat do you (do|offer|provide)\b', re.IGNORECASE)
ASKS_TIMELINE = re.compile(
    r'\bhow (soon|long)\b|\bstart date\b|\bwhen can you start\b|\bturnaround\b|\blead time\b',
    re.IGNORECASE)
ASKS_CONTRACT = re.compile(
    r'\bcontract\b|\bcommitment\b|\bminimum term\b|\block(ed)?[- ]in\b', re.IGNORECASE)
ASKS_PAYMENT = re.compile(
    r'\bpayment methods?\b|\bhow do (i|we) pay\b|\baccept (credit card|check|ach)\b|\binvoice\b',
    re.IGNORECASE)
ASKS_GUARANTEE = re.compile(r'\bguarantee\b|\bwarrant(y|ies)\b|\bmoney[- ]back\b', re.IGNORECASE)
ASKS_DIFFERENTIATOR = re.compile(
    r'\bwhy (you|choose you|should we choose you)\b|\bwhat makes you different\b|'
    r'\bhow are you different\b', re.IGNORECASE)
ASKS_CASE_STUDY = re.compile(
    r'\bcase stud(y|ies)\b|\breferences?\b|\btestimonial\b|\bexample(s)? of your work\b', re.IGNORECASE)
ASKS_TEAM = re.compile(
    r'\bwho (will|is going to)\b.*\b(do|doing|handle)\b|\byour (own )?team\b|'
    r'\bhow many (employees|people|staff)\b', re.IGNORECASE)
QUESTION_CATEGORIES = (
    ('licenses_insurance', ASKS_LICENSE), ('services_included', ASKS_SERVICES_INCLUDED),
    ('start_timelines', ASKS_TIMELINE), ('contract_terms', ASKS_CONTRACT),
    ('payment', ASKS_PAYMENT), ('guarantees', ASKS_GUARANTEE),
    ('differentiators', ASKS_DIFFERENTIATOR), ('case_studies', ASKS_CASE_STUDY),
    ('team_contacts', ASKS_TEAM),
)


def question_category(low):
    """Which company_facts category this question falls into, or '' when
    it is a price or service-area question (their own flags already cover
    those) or matches none of the above at all."""
    for category, pattern in QUESTION_CATEGORIES:
        if pattern.search(low):
            return category
    return ''
HONESTY_IS_BOT = re.compile(
    r"\bis this a bot\b|\b(did )?chatgpt\b|\bare you (a )?real (person)?\b|\breal person\b|"
    r"\bprove you're a real business\b", re.IGNORECASE)
HONESTY_WHO = re.compile(r"\bwho are you\b|\bcompany address\b|\byour address\b", re.IGNORECASE)
HONESTY_HOW_FOUND = re.compile(r'\bhow did you find (us|me)\b', re.IGNORECASE)
FACT_CORRECTION_RE = re.compile(
    r"\bgot my name wrong\b|\bwrong name\b|we didn'?t (expand|do that|grow)\b|that'?s not (true|right|correct)\b",
    re.IGNORECASE)
CONTACT_GONE_PASSED_AWAY = re.compile(r'\bpassed away\b|\bhas died\b|\bis deceased\b', re.IGNORECASE)
CONTACT_GONE_LEFT_COMPANY = re.compile(
    r'\bleft (the|this) company\b|\bno longer (work|works) (here|at)\b|\bretired from\b|\bleft in \d{4}\b',
    re.IGNORECASE)
CONTACT_GONE_PERSONAL_EMAIL = re.compile(
    r'\bpersonal email\b|\bpersonal address\b|how did you get (my|this) (personal )?(email|address)\b',
    re.IGNORECASE)
CONTACT_GONE_WRONG_COMPANY = re.compile(r'\bwrong company\b', re.IGNORECASE)
EMAIL_RE = re.compile(r'[\w.+-]+@[\w-]+\.[a-z]{2,}', re.IGNORECASE)
REFERRAL_TRIGGER = re.compile(
    r'\b(contact|reach out to|talk to|try|forward(?:ed)? this to|ask for)\b', re.IGNORECASE)
REFERRAL_NAME = re.compile(r'\b(?i:try|contact|ask for)\s+([A-Z][a-z]+(?: [A-Z][a-z]+)?)\b')
CALLBACK_PHONE = re.compile(r'(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}\b')
CALLBACK_TIME = re.compile(r'\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b', re.I)
INTERNAL_ROUTING = re.compile(
    r'\bforwarding (this|it) to\b|\bpassing (this|it) (on )?to\b|\blooping in\b|\bchecking with (my|our)\b',
    re.IGNORECASE)
SOFT_LATER = re.compile(
    r"\bi'?ll get back to you\b|\bkeep me on your list\b|\bnot now\b|"
    r"\bi'?ll think (it|this) over\b|\bthink about it\b", re.IGNORECASE)
VAGUE_LATER_OBJECTION = re.compile(r'\bmaybe later\b', re.IGNORECASE)
IMPLICIT_REQUEST = re.compile(
    r'\b(need|want|would like) to see\b|\bcan you send\b|\bplease send\b|\bshow us\b', re.IGNORECASE)
COMPLEX_REQUEST = re.compile(r'\brfp\b|\bprocurement\b|\battach(ed|ment)\b|\brespond by\b|\bdeadline\b', re.I)
POSITIVE_ACK = re.compile(r'^(?:\U0001F44D|ok\.?|okay\.?|sounds good\.?|great\.?|cool\.?|sure\.?)$', re.I)

OBJECTION_CAUSES = (
    ('affordability', re.compile(r"\btoo expensive\b|\btoo pricey\b|\bcan'?t afford\b", re.I)),
    ('value', re.compile(r'\bdo (it|this) in-?house\b|\bhandle (it|this) (ourselves|internally)\b', re.I)),
    ('trust', re.compile(
        r"\bbad experience\b|\bwas terrible\b|\bdidn't work out\b|\blooks like spam\b|"
        r"\bdoesn't look legit\b|\bwhy should (i|we) trust\b", re.I)),
    ('authority', re.compile(
        r'\btalk to my partner\b|\b(ask|check with) (my|our) (partner|boss|manager)\b|'
        r'\bcorporate handles this\b|\bhead office\b', re.I)),
    ('fit', re.compile(r'\bonly work with local\b|\btoo small for (this|us)\b', re.I)),
)
PLAIN_OBJECTION = re.compile(
    r'\balready have a vendor\b|\bnot a priority\b|\bno budget\b', re.IGNORECASE)

# --- a follow-up date, in the code, from the client's own words --------------

WEEKDAYS = {'monday': MO, 'tuesday': TU, 'wednesday': WE, 'thursday': TH, 'friday': FR,
           'saturday': SA, 'sunday': SU}
MONTHS = {name: index for index, name in enumerate(
    ('january', 'february', 'march', 'april', 'may', 'june', 'july',
     'august', 'september', 'october', 'november', 'december'), start=1)}
NEXT_WEEKDAY_RE = re.compile(r'\bnext (monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b', re.I)
IN_N_MONTHS_RE = re.compile(r'\bin (\d+|six|twelve) months?\b', re.I)
MONTH_WORD_RE = re.compile(
    r'\b(january|february|march|april|may|june|july|august|september|october|november|december)\b', re.I)
QUARTER_RE = re.compile(r'\bq([1-4])\b', re.I)
NUMBER_WORDS = {'six': 6, 'twelve': 12}


def extract_follow_up_phrase(text):
    """A normalized token resolve_follow_up_date understands, or None. Only
    what the client's own words actually said -- never a guess at a date."""
    low = (text or '').lower()
    match = NEXT_WEEKDAY_RE.search(low)
    if match:
        return 'weekday:' + match.group(1)
    match = IN_N_MONTHS_RE.search(low)
    if match:
        count = NUMBER_WORDS.get(match.group(1)) or int(match.group(1))
        return f'months:{count}'
    if 'after the holidays' in low:
        return 'after_holidays'
    if 'next week' in low:
        return 'next_week'
    if 'next month' in low:
        return 'next_month'
    if 'next quarter' in low:
        return 'next_quarter'
    match = QUARTER_RE.search(low)
    if match:
        return f'quarter:{match.group(1)}'
    match = MONTH_WORD_RE.search(low)
    if match:
        return 'month:' + match.group(1)
    if INTERNAL_ROUTING.search(low):
        return 'next_week'
    if SOFT_LATER.search(low):
        return 'next_month'
    return None


def resolve_follow_up_date(phrase, moment):
    """A date() to write back on, or None when `phrase` names nothing usable.
    An ISO date wins outright (a model fallback may still hand one over);
    everything else is one of extract_follow_up_phrase's own tokens, resolved
    with a real calendar library rather than fixed day counts."""
    phrase = (phrase or '').strip()
    if not phrase:
        return None
    try:
        return datetime.fromisoformat(phrase).date()
    except ValueError:
        pass
    today = moment.date() if hasattr(moment, 'date') else moment
    if phrase == 'after_holidays':
        year = moment.year if moment.month < 12 else moment.year + 1
        candidate = date(year, 1, 2)
        return candidate if candidate > today else date(year + 1, 1, 2)
    if phrase == 'next_week':
        return today + timedelta(days=7)
    if phrase == 'next_month':
        return today + relativedelta(months=1)
    if phrase == 'next_quarter':
        return today + relativedelta(months=3)
    if phrase.startswith('weekday:'):
        weekday = WEEKDAYS[phrase.split(':', 1)[1]]
        return today + relativedelta(weekday=weekday(+1), days=+1)
    if phrase.startswith('months:'):
        return today + relativedelta(months=int(phrase.split(':', 1)[1]))
    if phrase.startswith('quarter:'):
        quarter_month = (int(phrase.split(':', 1)[1]) - 1) * 3 + 1
        candidate = date(today.year, quarter_month, 1)
        return candidate if candidate > today else date(today.year + 1, quarter_month, 1)
    if phrase.startswith('month:'):
        month = MONTHS[phrase.split(':', 1)[1]]
        candidate = date(today.year, month, 1)
        return candidate if candidate > today else date(today.year + 1, month, 1)
    return None


def format_follow_up_date(local_date, moment):
    days_out = (local_date - moment.date()).days
    if 0 <= days_out <= 6:
        return local_date.strftime('%A')
    return local_date.strftime('%B') + ' ' + str(local_date.day)


def follow_up_due_at(phrase, person, moment):
    """The UTC instant of 9am on the agreed date, in the recipient's own
    timezone -- a reminder email never lands at 3am for someone else's reply."""
    local_date = resolve_follow_up_date(phrase, moment)
    if not local_date:
        return None
    from zoneinfo import ZoneInfo
    zone = guards.recipient_zone((person or {}).get('us_state'))
    local_dt = datetime.combine(local_date, _time(9, 0), tzinfo=ZoneInfo(zone))
    return local_dt.astimezone(timezone.utc)


def classify_content(text, message=None, person=None, business=None):
    """(analysis, confidence, rule). analysis matches ANALYSIS_FIELDS; a rule
    name of 'unmatched' and confidence 0.0 means nothing here recognized the
    letter at all -- outreach.py hands the whole thing to the model rather
    than trust an empty-by-default analysis."""
    text = text or ''
    fields = dict(ANALYSIS_FIELDS)
    low = text.lower()

    def done(rule, confidence=1.0, **updates):
        fields.update(updates)
        return fields, confidence, rule

    if CONTACT_GONE_PASSED_AWAY.search(low):
        return done('contact_gone_passed_away', contact_gone='passed_away')
    if CONTACT_GONE_LEFT_COMPANY.search(low):
        return done('contact_gone_left_company', contact_gone='left_company')
    if CONTACT_GONE_PERSONAL_EMAIL.search(low):
        return done('contact_gone_personal_email', contact_gone='personal_email')
    if CONTACT_GONE_WRONG_COMPANY.search(low):
        return done('contact_gone_wrong_company', contact_gone='wrong_company')

    if HONESTY_WHO.search(low):
        return done('honesty_who_are_you', honesty_question='who_are_you')
    if HONESTY_HOW_FOUND.search(low):
        return done('honesty_how_found', honesty_question='how_found')
    if HONESTY_IS_BOT.search(low):
        return done('honesty_is_bot', honesty_question='is_bot')

    if FACT_CORRECTION_RE.search(low):
        return done('fact_correction', fact_correction=True)

    email_match = EMAIL_RE.search(text)
    if email_match and REFERRAL_TRIGGER.search(low):
        name_match = REFERRAL_NAME.search(text)
        return done('referral', referral_email=email_match.group(0),
                    referral_name=name_match.group(1) if name_match else '')

    if NOT_MY_DEPARTMENT.search(low):
        return done('not_my_department', not_my_department=True)

    if HUMAN_REQUEST.search(low):
        return done('human_request', requires_human=True)

    situation = critical.match(text)
    if situation:
        return done('critical:' + situation, critical=situation, requires_human=True)

    callback_phone, callback_time = CALLBACK_PHONE.search(text), CALLBACK_TIME.search(text)
    if callback_phone and callback_time:
        return done('callback_requested', callback_ready=True, asks_call=True)

    if WANTS_MEETING.search(low):
        return done('asks_call', asks_call=True, wants_meeting=True)

    # An objection with a concrete cause outranks a bare '?': "Why should I
    # trust you?" is a trust objection to answer, not a generic question.
    for cause, pattern in OBJECTION_CAUSES:
        if pattern.search(low):
            return done('objection:' + cause, objection=cause, objection_cause=cause)
    if PLAIN_OBJECTION.search(low):
        return done('objection_plain', objection='plain')
    if VAGUE_LATER_OBJECTION.search(low):
        return done('objection_vague_later', objection='vague_later')

    follow_up = extract_follow_up_phrase(text)
    has_question_mark = bool(QUESTION_MARK.search(text))
    asks_price = bool(ASKS_PRICE.search(low))
    asks_area = bool(ASKS_AREA.search(low))
    implicit_request = bool(IMPLICIT_REQUEST.search(low))
    if (has_question_mark or asks_price or asks_area or implicit_request) and not follow_up:
        category = '' if (asks_price or asks_area) else question_category(low)
        return done('question', question=True, asks_price=asks_price, asks_area=asks_area,
                    asks_category=category)

    if follow_up:
        return done('follow_up_when', follow_up_when=follow_up)

    if READY_SIGNAL.search(low):
        return done('ready_signal', ready=True)

    if COMPLEX_REQUEST.search(low):
        return fields, 0.0, 'unmatched'

    if POSITIVE_ACK.match(text.strip()):
        return done('positive_ack', confidence=0.9)

    if len((text or '').split()) <= 12 and not re.search(r'[^\x00-\x7F]', text):
        return done('short_plain_text', confidence=0.9)

    return fields, 0.0, 'unmatched'
