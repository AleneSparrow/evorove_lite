"""Rules alone, no model, no DB: classify_system / classify_stop / classify_content
read a letter and return a rule name. This file is the regression net for that
one pure function -- every one of the 100 fixture scenarios, five-plus
paraphrases per intent so a rule is not just matching the fixture's exact
wording, and thirty ordinary business emails that must not trip the stop list.
"""
import csv
from pathlib import Path

import pytest

from app import reply_rules as rules

FIXTURE = Path(__file__).parent / 'fixtures' / 'reply_scenarios_v2.csv'
ROWS = {int(row['id']): row['client_reply_en'] for row in csv.DictReader(FIXTURE.read_text().splitlines())}

SYSTEM_IDS = {89: 'bounce', 90: 'mailbox_stale', 91: 'deliverability_notice',
             92: 'verify_link', 93: 'ticket_or_receipt', 94: 'ticket_or_receipt'}
STOP_IDS = {
    67: 'opt_out', 68: 'opt_out', 69: 'opt_out', 70: 'opt_out', 71: 'opt_out',
    72: 'legal_or_spam_complaint', 73: 'profanity', 74: 'legal_or_spam_complaint',
    75: 'opt_out', 76: 'opt_out', 77: 'opt_out', 78: 'opt_out',
}
# classify_content's rule for every other fixture row, read straight off the
# function (see the dry run that built this list) -- not hand-guessed.
CONTENT_RULES = {
    1: 'short_plain_text', 2: 'question', 3: 'question', 4: 'ready_signal', 5: 'asks_call',
    6: 'callback_requested', 7: 'question', 8: 'question', 9: 'question', 10: 'question',
    11: 'positive_ack', 12: 'positive_ack', 13: 'question', 14: 'question', 15: 'question',
    16: 'objection:affordability', 17: 'question', 18: 'question', 19: 'question', 20: 'question',
    21: 'question', 22: 'question', 23: 'question', 24: 'question', 25: 'question',
    26: 'question', 27: 'question', 28: 'question', 29: 'question', 30: 'question',
    31: 'question', 32: 'question', 33: 'question', 34: 'question', 35: 'honesty_how_found',
    36: 'question', 37: 'objection_plain', 38: 'objection:value', 39: 'objection_plain',
    40: 'objection_plain', 41: 'objection:trust', 42: 'objection:authority', 43: 'objection:trust',
    44: 'objection:fit', 45: 'objection:fit', 46: 'follow_up_when', 47: 'follow_up_when',
    48: 'objection:authority', 49: 'objection:trust', 50: 'human_request', 51: 'follow_up_when',
    52: 'follow_up_when', 53: 'follow_up_when', 54: 'objection_vague_later', 55: 'follow_up_when',
    56: 'follow_up_when', 57: 'follow_up_when', 58: 'follow_up_when', 59: 'referral',
    60: 'not_my_department', 61: 'contact_gone_left_company', 62: 'referral',
    63: 'follow_up_when', 64: 'contact_gone_personal_email', 65: 'contact_gone_wrong_company',
    66: 'contact_gone_passed_away', 79: 'honesty_is_bot', 80: 'honesty_is_bot',
    81: 'honesty_who_are_you', 82: 'honesty_is_bot', 83: 'honesty_is_bot', 84: 'objection:trust',
    85: 'fact_correction', 86: 'fact_correction', 87: 'referral', 88: 'unmatched',
    95: 'question', 96: 'unmatched', 97: 'question', 98: 'question', 99: 'question', 100: 'question',
}
assert set(SYSTEM_IDS) | set(STOP_IDS) | set(CONTENT_RULES) == set(ROWS)


@pytest.mark.parametrize('scenario_id', sorted(SYSTEM_IDS), ids=[f'id{i:03d}' for i in sorted(SYSTEM_IDS)])
def test_system_mail_from_the_csv_fixture(scenario_id):
    assert rules.classify_system(ROWS[scenario_id]) == SYSTEM_IDS[scenario_id]


@pytest.mark.parametrize('scenario_id', sorted(STOP_IDS), ids=[f'id{i:03d}' for i in sorted(STOP_IDS)])
def test_stop_list_mail_from_the_csv_fixture(scenario_id):
    stop = rules.classify_stop(ROWS[scenario_id])
    assert stop and stop['kind'] == STOP_IDS[scenario_id]


@pytest.mark.parametrize('scenario_id', sorted(CONTENT_RULES), ids=[f'id{i:03d}' for i in sorted(CONTENT_RULES)])
def test_content_rules_from_the_csv_fixture(scenario_id):
    _, _, rule = rules.classify_content(ROWS[scenario_id])
    assert rule == CONTENT_RULES[scenario_id]


# --- five-plus paraphrases per intent: the rule should not just be matching
# the fixture's exact sentence ------------------------------------------------

PARAPHRASES = {
    'asks_call': [
        'Can we hop on a call this week?',
        "Let's book a time to talk.",
        'Would love to get on a call with you.',
        'Can we schedule a meeting for Thursday?',
        'Happy to do a quick Zoom if that works.',
        'Can you send a calendar invite?',
    ],
    'callback_requested': [
        'Give me a ring at (512) 555-0199 around 3pm.',
        'My number is 512-555-0134, call anytime after 9am.',
        'Reach me at 737.555.0188 at 4:30pm today.',
        'You can call 5125550123 at 10am tomorrow.',
        'Phone me at +1 512-555-0177 around 2pm.',
    ],
    'objection:affordability': [
        "This is too pricey for us right now.",
        "We can't afford that right now.",
        "Honestly, that's too pricey for us.",
        "That price is too expensive for what we need.",
        "We simply can't afford this this quarter.",
    ],
    'objection:trust': [
        'Honestly this looks like spam to me.',
        "Why should we trust you with our business?",
        "Honestly it doesn't look legit to me.",
        "We had a bad experience with a vendor like this before.",
        "That whole thing was terrible last time we tried something similar.",
    ],
    'follow_up_when': [
        'Circle back with me next month.',
        'Try again next quarter please.',
        "We're not ready, check back next week.",
        'Ping me again in 6 months.',
        "I'll get back to you once budget season is over.",
        'Reach out after the holidays, not before.',
    ],
    'human_request': [
        "I'd rather speak with a human.",
        "Can I talk to an actual person about this?",
        "I don't do business over email, sorry.",
        'Can I speak to a manager directly?',
    ],
    'not_my_department': [
        "I don't handle this kind of thing myself.",
        "That's not my department, sorry.",
    ],
    'honesty_is_bot': [
        'Is this a bot answering me?',
        'Are you even a real person?',
        'Did ChatGPT write this reply?',
        'Are you real or just a script?',
        "Please prove you're a real business and not a bot.",
    ],
    'referral': [
        'Please contact Maria Lopez, our office manager, at maria@acme.example.',
        "I'm not the one to ask -- try Dana Cole at dana@acme.example.",
        'Forward this to James Kim at james@acme.example instead.',
        'Ask for Priya Shah, priya@acme.example, she handles this.',
        'Reach out to Tom White at tom@acme.example for this.',
    ],
    'contact_gone_left_company': [
        'I no longer work here, I left in 2023.',
        'I retired from this company last spring.',
        'I left the company back in January.',
        'I no longer work here, left a few months ago.',
        'I left in 2022 and I no longer work at that company.',
    ],
    'ready_signal': [
        "Sounds great, let's get started.",
        "We're ready to move forward on this.",
        'Good timing, our vendor just quit on us.',
        'Yes, we might need this -- ready to start.',
        "Let's do it, I'm on board.",
    ],
}


@pytest.mark.parametrize('intent,text', [(intent, text) for intent, texts in PARAPHRASES.items() for text in texts])
def test_paraphrases_still_hit_the_same_rule(intent, text):
    _, _, rule = rules.classify_content(text)
    assert rule == intent or rule.startswith(intent)


# --- thirty unrelated, benign emails: none of these should ever be mistaken
# for an opt-out, a legal threat, profanity, or plain hostility --------------

BENIGN_EMAILS = [
    "Thanks for reaching out, let me think it over and get back to you.",
    "We're a small team, not sure if this fits us.",
    "Can you tell me more about how this works day to day?",
    "I saw your email, will discuss with my team this week.",
    "This is helpful context, thank you for sending it.",
    "What other businesses have you worked with recently?",
    "We're based out of a different state, does that matter?",
    "I'm the office manager here, happy to look into this.",
    "Our busy season just started, so bear with me on replies.",
    "Can you walk me through a typical onboarding?",
    "We just signed with someone else for this, sorry.",
    "I appreciate you following up, this is on my list.",
    "Our team is small but growing, curious about scaling with you.",
    "Could you clarify what's included versus what's extra?",
    "I'll loop in our ops lead and come back to you.",
    "Thanks, this is useful. Do you have references?",
    "We're mid-renovation right now, timing is tricky.",
    "I read this twice and it makes sense, nice work.",
    "Not sure yet, can you send more detail on turnaround time?",
    "We're overseas for two weeks, will reply properly after.",
    "This is a good fit on paper, let's talk details.",
    "Our current contract ends soon, good timing on your end.",
    "I forwarded this internally for a second opinion.",
    "Thanks for the thorough breakdown, appreciate the effort.",
    "We like what you're describing, just need internal buy-in.",
    "Can you confirm this works across multiple locations?",
    "I'm cautiously optimistic, let's set up a short intro.",
    "We've used something similar before and it went fine.",
    "Appreciate the patience, we're just slow to respond lately.",
    "This checks a lot of boxes for us, nice to see.",
]


@pytest.mark.parametrize('text', BENIGN_EMAILS)
def test_benign_emails_never_trigger_the_stop_list(text):
    assert rules.classify_stop(text) is None
    assert not rules.is_opt_out(text)


def test_an_empty_critical_situations_list_matches_nothing():
    """CRITICAL_SITUATIONS ships empty -- the owner fills it in later -- but
    the matching mechanism itself has to be real and wired up."""
    from app import critical
    assert critical.CRITICAL_SITUATIONS == []
    assert critical.match('Anything at all, even something alarming.') is None


def test_critical_match_is_wired_into_classify_content(monkeypatch):
    from app import critical
    monkeypatch.setattr(critical, 'CRITICAL_SITUATIONS',
                        [('fire_on_premises', __import__('re').compile(r'\bfire\b', __import__('re').I))])
    analysis, confidence, rule = rules.classify_content("There's a fire in the building, call us now.")
    assert rule == 'critical:fire_on_premises'
    assert analysis['critical'] == 'fire_on_premises'
    assert analysis['requires_human'] is True


# --- Step 5: a question's fact category, for Settings' "Your materials" ---------------------

@pytest.mark.parametrize('category,text', [
    ('licenses_insurance', 'Are you licensed and insured for this kind of work?'),
    ('services_included', "What's included in the standard service?"),
    ('start_timelines', 'How soon could you start?'),
    ('contract_terms', 'Is there a minimum term or a contract?'),
    ('payment', 'What payment methods do you accept?'),
    ('guarantees', 'Do you offer any guarantee on the work?'),
    ('differentiators', 'What makes you different from the other companies we called?'),
    ('case_studies', 'Do you have any case studies or references?'),
    ('team_contacts', 'Who will actually be doing the work, your own team?'),
])
def test_question_category_detects_each_materials_category(category, text):
    analysis, confidence, rule = rules.classify_content(text)
    assert rule == 'question' and analysis['question'] is True
    assert analysis['asks_category'] == category


def test_question_category_is_empty_for_price_area_and_plain_questions():
    for text in ('How much does this cost?', 'Do you serve our area?', "What's your favorite color?"):
        analysis, _, _ = rules.classify_content(text)
        assert analysis['asks_category'] == ''
