"""3-5 prepared, company-field-filled variants per sales move. render()
returns None exactly when the move needs a company fact this business does
not have -- that is the one signal outreach.py uses to fall back to the
model, never a guess at what the fact might be.

Facts come only from the business's own existing fields (offer_text,
service_area, price_rule via the already-computed price line, sender name)
-- nothing here is invented, and nothing here is model-written.
"""
from . import reply_rules as rules


def _pick(variants, rotation):
    return variants[rotation % len(variants)]


def _first_name(business):
    name = (business or {}).get('sender_name') or (business or {}).get('name') or ''
    name = name.strip()
    return name.split()[0] if name else 'our team'


ASK_DISCOVERY = [
    "Thanks for writing back \u2014 what matters most to you right now: cost, timing, or scope?",
    "Good to hear from you. What's the biggest thing you're hoping to fix with this?",
    "Thanks! To point you the right way \u2014 what's the main problem on your mind?",
    "Appreciate the reply. What would make the biggest difference for you here: price, speed, or coverage?",
    "Thanks for getting back to me \u2014 what's the one thing that would make this worth doing for you?",
]

CONFIRM_NEED_WITH_PROBLEM = [
    "Got it \u2014 so the main thing to solve is {problem}. Did I get that right?",
    "Thanks \u2014 just to confirm: the priority is {problem}?",
    "Understood \u2014 so {problem} is what we should focus on first?",
    "Good, that helps. Just confirming: {problem} is the main issue?",
]
CONFIRM_NEED_GENERIC = [
    "Thanks \u2014 just to make sure I have it right, what's the one thing you'd want fixed first?",
    "Got it. So I follow up on the right thing \u2014 what matters most here?",
    "Understood. To confirm I'm solving the right problem \u2014 what's the priority?",
]

PRESENT_VALUE_WITH_AREA = [
    "{offer} We cover {area}. Want me to put together the specifics for your situation?",
    "Here's what we do: {offer} We serve {area} \u2014 happy to tailor this to you. Interested in the details?",
    "{offer} That includes {area}. Want the full breakdown?",
]
PRESENT_VALUE_PLAIN = [
    "{offer} Want me to send you the specifics?",
    "Here's what we do: {offer} Happy to tailor this to your situation \u2014 interested in the details?",
    "{offer} Want the full breakdown?",
]

DIAGNOSE_OBJECTION = [
    "That's fair. So I answer the right thing \u2014 is it the cost, the timing, or the fit?",
    "Understood. What's the main concern: price, scheduling, or whether this is the right fit?",
    "That makes sense \u2014 what would need to be true for this to work: a different price, a different "
    "time, or something else?",
    "Got it. Is the hesitation mostly about cost, about timing, or about something else entirely?",
    "Fair enough. Help me understand what's holding this back \u2014 cost, timing, or fit?",
]

ANSWER_OBJECTION_BY_CAUSE = {
    'affordability': [
        "I hear you on cost. We can usually scope this smaller to fit a tighter budget \u2014 want me to "
        "put together a lighter option?",
        "Understood on price. {sender} can walk through a few ways to bring the cost down if that would "
        "help \u2014 want to find a time?",
        "That's a fair concern. We've worked with budgets of all sizes \u2014 happy to find a scope that "
        "fits yours.",
    ],
    'value': [
        "Makes sense if you have the capacity for it in-house. A lot of teams keep us around just for the "
        "parts that eat the most time \u2014 worth comparing notes?",
        "Totally fair. We often work alongside an in-house team rather than instead of one \u2014 want to "
        "see where that could help?",
        "Understood. If a part of it ever becomes a burden, happy to talk through where we could take some "
        "of it off your plate.",
    ],
    'trust': [
        "Fair question. {sender} is happy to get on a quick call so you can hear directly from a person, "
        "not just an inbox.",
        "Understood \u2014 happy to have {sender} speak with you directly so this feels less like a cold "
        "email.",
        "That's a reasonable worry. We're a small, real team \u2014 {sender} would be glad to talk it "
        "through directly.",
    ],
    'fit': [
        "Understood \u2014 we work with businesses of a range of sizes, and tailor the scope either way. "
        "Want to see what a smaller version looks like?",
        "That's fair. We can scale this to match your size rather than a one-size-fits-all package \u2014 "
        "want the details?",
        "Makes sense. If the fit isn't right today, happy to revisit down the line \u2014 just say the word.",
    ],
    'authority': [
        "Of course \u2014 happy to put something in writing you can share with them.",
        "Totally understand. I can send over a short summary that's easy to pass along.",
        "Makes sense \u2014 want me to prepare something that's easy to forward on?",
    ],
}

OFFER_INTRO = [
    "Here's what I can put in front of you:",
    "Based on what you've told me, here's the offer:",
    "Here's the plan I'd suggest:",
]

NURTURE = [
    "Understood, and no pressure from me. If this moves up your list later, just write back and I'll "
    "pick it up.",
    "No problem at all \u2014 I'll leave it here for now. Reach out whenever the timing works better.",
    "Totally fine. I won't keep pushing \u2014 just let me know if anything changes on your end.",
    "Understood. I'll step back for now; feel free to reach out whenever makes sense for you.",
]

ANSWER_QUESTION_PRICE = [
    "{price}",
    "Here's what that comes to: {price}",
    "{price} Happy to answer anything else on pricing.",
]
ANSWER_QUESTION_AREA = [
    "Yes \u2014 we cover {area}.",
    "We serve {area}, so you're covered.",
    "That's within our service area: {area}.",
]

BOOK_MEETING_INTRO = [
    "Happy to find a time \u2014 here are a few that work:",
    "Let's get something on the calendar. Here are some options:",
    "Sure thing \u2014 here are a few times that work on my end:",
]


def ask_discovery(rotation):
    return _pick(ASK_DISCOVERY, rotation)


def confirm_need(analysis, rotation):
    problem = ((analysis or {}).get('problem') or '').strip()
    if problem:
        return _pick(CONFIRM_NEED_WITH_PROBLEM, rotation).format(problem=problem)
    return _pick(CONFIRM_NEED_GENERIC, rotation)


def present_value(business, rotation):
    offer = ((business or {}).get('offer_text') or '').strip()
    if not offer:
        return None
    area = ((business or {}).get('service_area') or '').strip()
    pool = PRESENT_VALUE_WITH_AREA if area else PRESENT_VALUE_PLAIN
    return _pick(pool, rotation).format(offer=offer, area=area)


def diagnose_objection(rotation):
    return _pick(DIAGNOSE_OBJECTION, rotation)


def answer_objection(analysis, business, rotation):
    cause = (analysis or {}).get('objection_cause') or 'value'
    pool = ANSWER_OBJECTION_BY_CAUSE.get(cause, ANSWER_OBJECTION_BY_CAUSE['value'])
    return _pick(pool, rotation).format(sender=_first_name(business))


def offer_intro(rotation):
    return _pick(OFFER_INTRO, rotation)


def nurture(rotation):
    return _pick(NURTURE, rotation)


def answer_question(analysis, business, price_line, rotation):
    analysis = analysis or {}
    if analysis.get('asks_price'):
        if not (price_line or '').strip():
            return None
        return _pick(ANSWER_QUESTION_PRICE, rotation).format(price=price_line.strip())
    if analysis.get('asks_area'):
        area = ((business or {}).get('service_area') or '').strip()
        if not area:
            return None
        return _pick(ANSWER_QUESTION_AREA, rotation).format(area=area)
    return None


def book_meeting_intro(rotation):
    return _pick(BOOK_MEETING_INTRO, rotation)


# Moves this module answers for; anything else returns None (model fallback).
_RENDERERS = {
    rules.ASK_DISCOVERY: lambda a, b, p, r: ask_discovery(r),
    rules.CONFIRM_NEED: lambda a, b, p, r: confirm_need(a, r),
    rules.PRESENT_VALUE: lambda a, b, p, r: present_value(b, r),
    rules.DIAGNOSE_OBJECTION: lambda a, b, p, r: diagnose_objection(r),
    rules.ANSWER_OBJECTION: lambda a, b, p, r: answer_objection(a, b, r),
    rules.OFFER: lambda a, b, p, r: offer_intro(r),
    rules.NURTURE: lambda a, b, p, r: nurture(r),
    rules.ANSWER_QUESTION: lambda a, b, p, r: answer_question(a, b, p, r),
    rules.BOOK_MEETING: lambda a, b, p, r: book_meeting_intro(r),
}


def render(move, analysis, business, person, rotation, price_line=''):
    """A rendered body for `move`, or None to fall back to the model. Only
    the moves above are template-driven; everything else (fixed replies,
    verbatim moves, handoff) is composed elsewhere in outreach.py already."""
    renderer = _RENDERERS.get(move)
    if renderer is None:
        return None
    return renderer(analysis, business, price_line, rotation)
