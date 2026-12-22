"""Cycle 2 end to end on a fake SMTP, a fake IMAP and a stub LLM. No network."""
from datetime import timedelta
from email.message import EmailMessage
from uuid import uuid4

import pytest

from app import billing, guards, outreach
from app.db import connect
from test_guards import DAYTIME, EVENING, add_out_messages, make_business, make_person, settings  # noqa: F401


class FakeSmtp:
    """Records what would have gone out; raises what the test asks it to raise."""

    def __init__(self, error=None):
        self.sent, self.targets, self.error = [], [], error

    def __call__(self, target, message):
        if self.error:
            raise self.error
        self.targets.append(target)
        self.sent.append(message)

    @property
    def bodies(self):
        return [message.get_content() for message in self.sent]


def stub_llm(analysis=None, body=None, error=None):
    """Stands in for llm.ask: one canned answer per purpose."""
    calls = []

    def ask(system, user, *, schema=None, web_search=False, max_uses=5, purpose, business_id=None, **_):
        calls.append(purpose)
        if error:
            raise error
        if purpose == 'sales_analysis':
            return dict({'problem': '', 'desired_outcome': '', 'objection': '', 'objection_cause': '',
                         'ready': False, 'hostile': False, 'requires_human': False}, **(analysis or {}))
        return {'body': body if body is not None else 'Thanks — what is slowest for you today?'}

    ask.calls = calls
    return ask


def inbound(text, *, sender='dana@clinic.example', subject='Re: A note for Dana', uid=11,
            in_reply_to=None, references=None, headers=None):
    """A real RFC 5322 message, parsed by the same code IMAP output goes through."""
    message = EmailMessage()
    message['From'] = sender
    message['To'] = 'sales@acme.example'
    message['Subject'] = subject
    message['Message-ID'] = '<inbound-%s@clinic.example>' % uid
    if in_reply_to:
        message['In-Reply-To'] = in_reply_to
    if references:
        message['References'] = references
    for name, value in (headers or {}).items():
        message[name] = value
    message.set_content(text)
    return outreach.parse_email(uid, message.as_bytes())


def fake_imap(messages, newest=None, uidvalidity=1):
    """`newest` stands in for a first-ever poll, which only records the position."""
    def fetch(target, last_uid, last_uidvalidity=None):
        if newest is not None:
            return [], newest, uidvalidity
        return messages, (messages[-1]['uid'] if messages else last_uid), uidvalidity
    return fetch


def people(settings):
    with connect(settings.db_path) as db:
        return [dict(row) for row in db.execute('SELECT * FROM people ORDER BY created_at,id')]


def messages(settings, person_id=None):
    with connect(settings.db_path) as db:
        if person_id:
            rows = db.execute('SELECT * FROM messages WHERE person_id=? ORDER BY created_at,id', (person_id,))
        else:
            rows = db.execute('SELECT * FROM messages ORDER BY created_at,id')
        return [dict(row) for row in rows]


def log_events(settings):
    with connect(settings.db_path) as db:
        return [(row[0], row[1]) for row in db.execute('SELECT event,detail FROM log ORDER BY id')]


# --- the first letter -------------------------------------------------------

def test_first_letter_opens_with_the_pain_and_promises_nothing(settings):
    make_business(settings)
    person = make_person(settings)
    smtp = FakeSmtp()
    assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME) == 1

    body = smtp.bodies[0]
    paragraphs = [block.strip() for block in body.split('\n\n') if block.strip()]
    assert paragraphs[0] == 'Hi Dana,'
    # Pain first, then touch: the pain is the opening sentence and ends with one full stop.
    assert paragraphs[1] == 'Something I noticed: front desk returns calls two days late.'
    assert paragraphs[1].count('.') == 1
    assert not outreach.SENSITIVE_CLAIM.search(body)
    assert 'offer' not in body.lower() and 'pay.example.com' not in body
    assert len(smtp.sent[0]['Subject']) <= outreach.SUBJECT_MAX

    stored = messages(settings, person['id'])
    assert [(row['direction'], row['move']) for row in stored] == [('out', 'greet')]
    assert stored[0]['smtp_message_id'] == smtp.sent[0]['Message-ID']
    assert people(settings)[0]['stage'] == 'in_progress'


def test_first_letter_carries_the_footer_and_one_click_headers(settings):
    make_business(settings)
    person = make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)

    body, message = smtp.bodies[0], smtp.sent[0]
    assert '100 Main Street, Austin, TX 78701' in body
    assert guards.unsubscribe_url(settings, 'biz-1', person['id']) in body
    assert message['List-Unsubscribe-Post'] == 'List-Unsubscribe=One-Click'
    assert message['From'] == 'Alena <sales@acme.example>'
    assert smtp.targets[0]['password'] == 'smtp-secret'


@pytest.mark.parametrize('name,first_name', [
    ('Dana Reed', 'Dana'), ('Dana', 'Dana'), ("Mary O'Brien Smith", 'Mary'),
    ('Smith-Jones', 'Smith-Jones'), ('  Dana   Reed  ', 'Dana'),
])
def test_usable_person_name_accepts_one_to_three_title_case_words(name, first_name):
    assert outreach.usable_person_name(name) == first_name


@pytest.mark.parametrize('name', [
    None, '', '   ', 'Reed Dental Clinic LLC',  # 4 words, and a company word anyway
    'Sales Team', 'Front Desk', 'ACME SOLUTIONS', 'dana reed',  # not title case
    'Dana\nReed', 'Dana\r\nReed', 'dana@clinic.example', '123 Main',
])
def test_usable_person_name_rejects_anything_that_is_not_a_human_name(name):
    assert outreach.usable_person_name(name) is None


def test_first_letter_greets_plainly_when_the_name_is_not_usable(settings):
    make_business(settings)
    make_person(settings, name='Reed Dental Clinic LLC')
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    body, message = smtp.bodies[0], smtp.sent[0]
    assert body.startswith('Hi,\n\n')
    assert 'Reed Dental Clinic LLC' not in body
    assert message['Subject'] == 'A note from Acme'


def test_a_person_with_no_email_is_never_contacted(settings):
    make_business(settings)
    make_person(settings, email='')
    smtp = FakeSmtp()
    assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME) == 0
    assert smtp.sent == []


def test_nobody_is_written_to_twice(settings):
    make_business(settings)
    make_person(settings)
    smtp = FakeSmtp()
    assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME) == 1
    assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME) == 0


def test_each_guard_blocks_the_send_and_says_why(settings):
    make_business(settings, outreach_paused=1)
    make_person(settings)
    smtp = FakeSmtp()
    assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME) == 0
    assert smtp.sent == []
    assert ('send_blocked', 'outreach_paused') in log_events(settings)


def test_quiet_hours_skip_one_recipient_without_stopping_the_run(settings):
    make_business(settings)
    make_person(settings, email='east@clinic.example', us_state='NY')
    make_person(settings, email='west@clinic.example', us_state='CA')
    smtp = FakeSmtp()
    assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=EVENING) == 1
    assert smtp.sent[0]['To'] == 'west@clinic.example'
    assert ('send_blocked', 'quiet_hours') in log_events(settings)


def test_the_daily_cap_stops_the_run(settings):
    make_business(settings, daily_cap=2)
    for index in range(4):
        make_person(settings, email='p%d@clinic.example' % index)
    smtp = FakeSmtp()
    assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME) == 2
    assert ('send_blocked', 'daily_cap') in log_events(settings)


def test_a_pain_carrying_a_claim_is_never_quoted(settings):
    make_business(settings)
    make_person(settings, pain='clinic advertises a 50% discount on every cleaning')
    smtp = FakeSmtp()
    assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME) == 0
    assert ('send_blocked', 'unsafe_pain') in log_events(settings)


def test_no_welcome_email_and_no_pain_skips_the_first_letter(settings):
    make_business(settings)  # no welcome_email set
    make_person(settings, pain='')
    smtp = FakeSmtp()
    assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME) == 0
    assert smtp.sent == []
    assert ('send_blocked', 'first_letter_skipped_no_pain') in log_events(settings)


def test_a_welcome_email_still_sends_with_no_pain(settings):
    make_business(settings, welcome_email='Hi {first_name}, welcome to {company}.')
    make_person(settings, pain='')
    smtp = FakeSmtp()
    assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME) == 1
    assert 'Hi Dana, welcome to Reed Dental.' in smtp.bodies[0]


def test_a_refused_recipient_is_suppressed_but_an_outage_is_not(settings):
    import smtplib
    make_business(settings)
    make_person(settings)
    refused = FakeSmtp(error=smtplib.SMTPRecipientsRefused({'dana@clinic.example': (550, b'no such user')}))
    assert outreach.send_first_letters('biz-1', settings=settings, send=refused, now_utc=DAYTIME) == 0
    assert guards.can_send('biz-1', 'dana@clinic.example', DAYTIME, settings=settings) == (False, 'suppressed')

    make_person(settings, email='two@clinic.example')
    outage = FakeSmtp(error=smtplib.SMTPAuthenticationError(535, b'bad credentials'))
    assert outreach.send_first_letters('biz-1', settings=settings, send=outage, now_utc=DAYTIME) == 0
    assert guards.can_send('biz-1', 'two@clinic.example', DAYTIME, settings=settings) == (True, '')
    assert ('smtp_error', 'two@clinic.example') in log_events(settings)


# --- the policy and the validator -------------------------------------------

def test_policy_precedence(settings):
    make_business(settings)
    business = {'offer_text': 'Two boards.', 'payment_link': 'https://pay.example.com/acme'}
    base = dict(outreach.ANALYSIS_FIELDS)
    assert outreach.decide(dict(base, requires_human=True, ready=True), set(), business) == outreach.HANDOFF
    assert outreach.decide(dict(base, objection='too expensive'), set(), business) == outreach.DIAGNOSE_OBJECTION
    assert outreach.decide(dict(base, objection='too expensive', objection_cause='affordability'),
                           set(), business) == outreach.ANSWER_OBJECTION
    assert outreach.decide(base, set(), business) == outreach.ASK_DISCOVERY
    known = dict(base, problem='calls go unanswered', desired_outcome='same-day callbacks')
    assert outreach.decide(known, set(), business) == outreach.CONFIRM_NEED
    assert outreach.decide(known, {outreach.CONFIRM_NEED}, business) == outreach.PRESENT_VALUE
    assert outreach.decide(dict(known, ready=True), {outreach.CONFIRM_NEED}, business) == outreach.OFFER
    assert outreach.decide(known, {outreach.CONFIRM_NEED, outreach.PRESENT_VALUE}, business) == outreach.NURTURE
    # Readiness without a configured offer never invents one.
    assert outreach.decide(dict(known, ready=True), {outreach.CONFIRM_NEED},
                           {'offer_text': '', 'payment_link': ''}) == outreach.PRESENT_VALUE


def test_decide_never_sends_the_offer_twice(settings):
    make_business(settings)
    business = {'offer_text': 'Two boards.', 'payment_link': 'https://pay.example.com/acme'}
    ready = dict(outreach.ANALYSIS_FIELDS, problem='calls go unanswered',
                 desired_outcome='same-day callbacks', ready=True)
    already_offered = {outreach.CONFIRM_NEED, outreach.PRESENT_VALUE, outreach.OFFER}
    # Still ready, still no objection, offer already sent: never OFFER again.
    assert outreach.decide(ready, already_offered, business) != outreach.OFFER
    assert outreach.decide(ready, already_offered, business) == outreach.NURTURE
    # A new objection after the offer is still answered, not ignored.
    objecting = dict(ready, objection='too expensive', objection_cause='affordability')
    assert outreach.decide(objecting, already_offered, business) == outreach.ANSWER_OBJECTION
    # A new, unanswered question after the offer still gets a discovery question.
    fresh_question = dict(outreach.ANALYSIS_FIELDS, ready=True)
    assert outreach.decide(fresh_question, already_offered, business) == outreach.ASK_DISCOVERY


def test_validator_rejects_what_the_model_may_not_say():
    assert outreach.validate('What is slowest for you?', outreach.ASK_DISCOVERY, '') == (True, [])
    assert outreach.validate('', outreach.ASK_DISCOVERY, '')[1] == ['length']
    assert 'ungrounded_claim' in outreach.validate('We can do 20% off.', outreach.PRESENT_VALUE, '')[1]
    # The same claim is fine when it is the owner's own approved offer text.
    assert outreach.validate('We can do 20% off.', outreach.PRESENT_VALUE, 'Launch deal: 20% off year one.')[0]
    assert 'unauthorized_execution' in outreach.validate(
        'Your booking is confirmed.', outreach.NURTURE, '')[1]
    assert 'link_or_contact_detail' in outreach.validate(
        'Pay at https://evil.example', outreach.OFFER, '')[1]


@pytest.mark.parametrize('text', [
    'Pay at HTTPS://evil.example', 'Pay at Http://evil.example', 'See WWW.evil.example',
])
def test_the_link_guard_is_not_fooled_by_capitalisation(text):
    assert 'link_or_contact_detail' in outreach.validate(text, outreach.OFFER, '')[1]


@pytest.mark.parametrize('text', [
    'Call acme-clinic.com for details.', 'Go to bit.ly/abc123 now.', 'See example.org/pricing today.',
    'Click <a href="https://evil.example">here</a> to pay.',
])
def test_a_schemeless_domain_or_html_link_is_still_a_link(text):
    assert 'link_or_contact_detail' in outreach.validate(text, outreach.OFFER, '')[1]


@pytest.mark.parametrize('text', [
    'Is that worth a quick look on your side?',
    'We serve clinics, e.g. dental and vision practices.',
    'Reach out any time -- our team is based in the U.S. and ready to help.',
    'Thanks for the detail. I think this is close to what we do.',
])
def test_ordinary_prose_with_sentence_ending_periods_is_not_a_link(text):
    assert outreach.validate(text, outreach.OFFER, '') == (True, [])


def test_untrusted_analysis_is_coerced_not_trusted():
    coerced = outreach.analysis_from({'problem': ['nope'], 'ready': 'yes', 'hostile': 1, 'extra': 'ignored'})
    assert coerced['ready'] is False and coerced['hostile'] is False
    assert set(coerced) == set(outreach.ANALYSIS_FIELDS)
    assert len(outreach.analysis_from({'problem': 'x' * 900})['problem']) == 200
    with pytest.raises(ValueError):
        outreach.analysis_from('not an object')


# --- replies ----------------------------------------------------------------

def test_a_reply_continues_the_same_person_and_is_answered_once(settings):
    make_business(settings)
    person = make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    first = smtp.sent[0]['Message-ID']
    reply = inbound('We do call people back late. What would you change?', in_reply_to=first)

    llm = stub_llm()
    assert outreach.poll_replies('biz-1', settings=settings, send=smtp,
                                 fetch=fake_imap([reply]), llm=llm, now_utc=DAYTIME) == 1
    assert len(people(settings)) == 1  # no duplicate person
    stored = messages(settings, person['id'])
    assert [row['direction'] for row in stored] == ['out', 'in', 'out']
    assert stored[2]['move'] == outreach.ANSWER_QUESTION  # "What would you change?" is a direct question
    assert stored[2]['in_reply_to'] == reply['message_id']
    assert smtp.sent[1]['In-Reply-To'] == reply['message_id']
    assert smtp.sent[1]['Subject'].startswith('Re: ')
    # No fact backs this question's template, so it falls back to the model --
    # but there is no more separate analysis call: rules classify, the model
    # only ever writes the one reply.
    assert llm.calls == ['contact_extract', 'sales_reply_fallback']
    assert '/c/' not in smtp.bodies[0]
    assert 'Prefer to reply in chat:' not in smtp.bodies[1]

    # The same IMAP message arriving twice is stored and answered once.
    assert outreach.poll_replies('biz-1', settings=settings, send=smtp,
                                 fetch=fake_imap([reply]), llm=llm, now_utc=DAYTIME) == 0
    assert len(messages(settings, person['id'])) == 3


def test_a_reply_includes_the_chat_link_only_when_enabled(settings):
    make_business(settings)
    person = make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET widget_chat_link=1 WHERE id=?', ('biz-1',))
    outreach.poll_replies('biz-1', settings=settings, send=smtp,
                         fetch=fake_imap([inbound('Tell me more.')]), llm=stub_llm(), now_utc=DAYTIME)
    assert 'Prefer to reply in chat: https://testserver/c/' in smtp.bodies[-1]


def test_a_reply_is_matched_by_sender_when_threading_headers_are_missing(settings):
    make_business(settings)
    person = make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    outreach.poll_replies('biz-1', settings=settings, send=smtp,
                          fetch=fake_imap([inbound('Tell me more.')]), llm=stub_llm(), now_utc=DAYTIME)
    assert len(people(settings)) == 1
    assert [row['direction'] for row in messages(settings, person['id'])] == ['out', 'in', 'out']


def test_mail_from_a_stranger_leaves_the_inbox_alone(settings):
    make_business(settings)
    make_person(settings)
    smtp = FakeSmtp()
    assert outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap(
        [inbound('Hello', sender='newsletter@elsewhere.example')]), llm=stub_llm()) == 0
    assert messages(settings) == []


def test_our_own_mail_and_auto_replies_are_ignored(settings):
    make_business(settings)
    make_person(settings)
    smtp = FakeSmtp()
    ours = inbound('loop', sender='sales@acme.example', uid=12)
    vacation = inbound('I am away', uid=13, subject='Automatic reply: A note for Dana')
    flagged = inbound('I am away', uid=14, headers={'Auto-Submitted': 'auto-replied'})
    assert outreach.poll_replies('biz-1', settings=settings, send=smtp,
                                 fetch=fake_imap([ours, vacation, flagged]), llm=stub_llm()) == 0
    assert smtp.sent == []


def test_stop_suppresses_the_address_loses_the_card_and_never_replies(settings):
    make_business(settings)
    person = make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    llm = stub_llm()
    assert outreach.poll_replies('biz-1', settings=settings, send=smtp,
                                 fetch=fake_imap([inbound('Unsubscribe me, please.')]), llm=llm) == 1
    assert len(smtp.sent) == 1  # only the first letter; no reply to an opt-out
    assert llm.calls == []  # the model is never asked about an opt-out
    assert people(settings)[0]['stage'] == 'lost'
    assert guards.can_send('biz-1', person['email'], DAYTIME, settings=settings) == (False, 'suppressed')
    assert [row['direction'] for row in messages(settings, person['id'])] == ['out', 'in']


@pytest.mark.parametrize('text', ['no', 'Not interested.', 'Take me off your list.', 'STOP'])
def test_every_opt_out_wording_is_honoured(settings, text):
    make_business(settings)
    make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap([inbound(text)]), llm=stub_llm())
    assert people(settings)[0]['stage'] == 'lost'
    assert len(smtp.sent) == 1


def test_a_hostile_reply_stops_contact_without_an_answer(settings):
    make_business(settings)
    make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    outreach.poll_replies('biz-1', settings=settings, send=smtp,
                          fetch=fake_imap([inbound('You are rude scammers.')]), llm=stub_llm())
    assert people(settings)[0]['stage'] == 'lost'
    assert len(smtp.sent) == 1
    assert ('outreach_stopped', 'hostile_reply') in log_events(settings)


def test_a_spam_complaint_stops_contact_and_notifies_the_owner(settings):
    # A filed complaint (as opposed to a plain opt-out) also tells the owner --
    # it is reputation risk, not just one lost lead.
    make_business(settings)
    make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    outreach.poll_replies('biz-1', settings=settings, send=smtp,
                          fetch=fake_imap([inbound('This is spam and I will report you.')]), llm=stub_llm())
    assert people(settings)[0]['stage'] == 'lost'
    assert len(smtp.sent) == 1  # the first letter only; no reply to a complaint
    assert ('outreach_stopped', 'legal_or_spam_complaint') in log_events(settings)
    assert any(event == 'handoff_needed' for event, _ in log_events(settings))


def test_hostile_chat_text_also_ends_the_conversation(settings):
    # next_reply (the chat widget's path) has no mailbox screening of its own
    # ahead of it the way handle_reply's inbox poll does -- classify_and_decide's
    # own stop check is the only thing standing between hostile chat text and
    # an ordinary sales reply.
    make_business(settings)
    person = make_person(settings)
    move, body = outreach.next_reply(
        {'id': 'biz-1'}, person, {'body': 'You are rude scammers.', 'channel': 'chat'}, settings=settings)
    assert move == outreach.END_CONTACT
    assert outreach.SAFE_FALLBACK[outreach.END_CONTACT] in body


def test_quoted_history_is_not_read_as_a_new_message(settings):
    assert outreach.reply_text('Sounds good.\n\nOn Tue someone wrote:\n> unsubscribe me') == 'Sounds good.'
    # ... so a quote of our own footer never looks like an opt-out.
    assert not outreach.is_opt_out(outreach.reply_text('Sounds good.\n> Unsubscribe: https://x/y'))


def test_the_offer_hands_over_the_owners_words_and_link(settings):
    make_business(settings)
    person = make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    with connect(settings.db_path) as db:
        db.execute("INSERT INTO messages(id,person_id,direction,subject,body,move,created_at)"
                   " VALUES (?,?,'out','s','b','confirm_need','2026-11-03T12:00:00+00:00')",
                   (str(uuid4()), person['id']))
    outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap(
        [inbound('Sounds great — send me the details.')]), llm=stub_llm(), now_utc=DAYTIME)

    letter = smtp.bodies[-1]
    assert 'Two boards and a weekly review.' in letter
    assert 'https://pay.example.com/acme' in letter
    assert messages(settings, person['id'])[-1]['move'] == outreach.OFFER
    assert people(settings)[0]['stage'] == 'offer_made'


def test_a_second_ready_reply_never_repeats_the_offer_link(settings):
    make_business(settings)
    person = make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    with connect(settings.db_path) as db:
        db.execute("INSERT INTO messages(id,person_id,direction,subject,body,move,created_at)"
                   " VALUES (?,?,'out','s','b','confirm_need','2026-11-03T12:00:00+00:00')",
                   (str(uuid4()), person['id']))
    outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap(
        [inbound('Sounds great — send me the details.', uid=11)], uidvalidity=1), llm=stub_llm(), now_utc=DAYTIME)
    assert messages(settings, person['id'])[-1]['move'] == outreach.OFFER

    # They say "ready" again -- no second link, and the move is never OFFER again.
    outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap(
        [inbound('Sounds great, I am ready to go.', uid=12)], uidvalidity=1), llm=stub_llm(), now_utc=DAYTIME)
    stored = messages(settings, person['id'])
    assert [row['move'] for row in stored if row['direction'] == 'out'].count(outreach.OFFER) == 1
    assert 'pay.example.com' not in smtp.bodies[-1]
    assert people(settings)[0]['stage'] == 'offer_made'


def test_an_objection_after_the_offer_is_still_answered(settings):
    make_business(settings)
    person = make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    with connect(settings.db_path) as db:
        db.execute("INSERT INTO messages(id,person_id,direction,subject,body,move,created_at)"
                   " VALUES (?,?,'out','s','b','confirm_need','2026-11-03T12:00:00+00:00')",
                   (str(uuid4()), person['id']))
    outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap(
        [inbound('Sounds great — send me the details.', uid=11)], uidvalidity=1), llm=stub_llm(), now_utc=DAYTIME)
    assert messages(settings, person['id'])[-1]['move'] == outreach.OFFER

    outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap(
        [inbound("That's too expensive.", uid=12)], uidvalidity=1), llm=stub_llm(), now_utc=DAYTIME)
    stored = messages(settings, person['id'])
    assert stored[-1]['move'] == outreach.ANSWER_OBJECTION
    assert [row['move'] for row in stored].count(outreach.OFFER) == 1


def test_a_model_that_invents_a_claim_is_replaced_by_the_safe_wording(settings):
    make_business(settings)
    make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    # A plain question in none of the fact categories (not price, not area,
    # not a materials category): compose_reply still has nothing to answer
    # it from and falls back to the model -- whose invented claim still has
    # to pass validate() like anything else it writes.
    outreach.poll_replies('biz-1', settings=settings, send=smtp,
                          fetch=fake_imap([inbound("What's your favorite color?")]),
                          llm=stub_llm(body='We guarantee 40% fewer missed calls, free for a month.'), now_utc=DAYTIME)
    letter = smtp.bodies[-1]
    assert 'guarantee' not in letter and '40%' not in letter
    assert outreach.SAFE_FALLBACK[outreach.ANSWER_QUESTION] in letter


def test_an_unavailable_model_still_answers_safely(settings):
    make_business(settings)
    make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    assert outreach.poll_replies('biz-1', settings=settings, send=smtp,
                                 fetch=fake_imap([inbound("What's your favorite color?")]),
                                 llm=stub_llm(error=RuntimeError('LLM is not installed')), now_utc=DAYTIME) == 1
    assert outreach.SAFE_FALLBACK[outreach.ANSWER_QUESTION] in smtp.bodies[-1]


def test_asks_price_with_no_price_rule_skips_the_model_and_logs_a_missing_fact(settings):
    make_business(settings)
    person = make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)

    def boom(*a, **k):
        raise AssertionError('the model must not be called for a missing-fact question')

    outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap([inbound('How much does it cost?')]),
                          llm=boom, now_utc=DAYTIME)
    assert outreach.MISSING_FACT_REPLY in smtp.bodies[-1]
    with connect(settings.db_path) as db:
        row = db.execute('SELECT * FROM missing_facts WHERE business_id=?', ('biz-1',)).fetchone()
    assert row['category'] == 'pricing' and row['person_id'] == person['id']


def test_a_materials_category_question_is_answered_from_company_facts_no_model(settings):
    from app import facts
    make_business(settings)
    make_person(settings)
    facts.extract(settings, 'biz-1', facts.add_file(
        settings, 'biz-1', 'terms.txt', 'text/plain', b'We carry $2M general liability insurance.')[0],
        llm=lambda *a, **k: {'facts': [{'category': 'licenses_insurance', 'answer': 'We carry $2M general liability insurance.'}]})
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)

    def boom(*a, **k):
        raise AssertionError('a fact already on file must not need the model')

    outreach.poll_replies('biz-1', settings=settings, send=smtp,
                          fetch=fake_imap([inbound('Are you licensed and insured for this kind of work?')]),
                          llm=boom, now_utc=DAYTIME)
    assert 'We carry $2M general liability insurance.' in smtp.bodies[-1]


def test_a_materials_category_question_with_no_fact_logs_a_missing_fact(settings):
    make_business(settings)
    person = make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)

    def boom(*a, **k):
        raise AssertionError('a missing fact must get the fixed reply, never the model')

    outreach.poll_replies('biz-1', settings=settings, send=smtp,
                          fetch=fake_imap([inbound('Do you offer any guarantee on the work?')]),
                          llm=boom, now_utc=DAYTIME)
    assert outreach.MISSING_FACT_REPLY in smtp.bodies[-1]
    with connect(settings.db_path) as db:
        row = db.execute('SELECT * FROM missing_facts WHERE business_id=?', ('biz-1',)).fetchone()
    assert row['category'] == 'guarantees' and row['person_id'] == person['id']


def test_i_dont_handle_this_asks_who_does_not_a_handoff(settings):
    make_business(settings)
    make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    outreach.poll_replies('biz-1', settings=settings, send=smtp,
                          fetch=fake_imap([inbound("I don't handle this.")]),
                          llm=lambda *a, **k: (_ for _ in ()).throw(AssertionError('no model for who_handles')),
                          now_utc=DAYTIME)
    assert outreach.WHO_HANDLES_TEXT in smtp.bodies[-1]


def test_a_question_for_a_human_gets_the_servers_own_wording(settings):
    make_business(settings)
    make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    llm = stub_llm(body='Sure, I will sign your DPA right now.')
    outreach.poll_replies('biz-1', settings=settings, send=smtp,
                          fetch=fake_imap([inbound("I don't do business over email.")]), llm=llm, now_utc=DAYTIME)
    assert outreach.SAFE_FALLBACK[outreach.HANDOFF] in smtp.bodies[-1]
    assert 'sign your DPA' not in smtp.bodies[-1]
    assert llm.calls == ['contact_extract']  # a handoff is never phrased by the model


def test_a_reply_is_stored_even_when_a_guard_blocks_the_answer(settings):
    make_business(settings)
    person = make_person(settings, us_state='NY')
    filler = make_person(settings, email='filler@clinic.example', stage='in_progress')
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    # The reply cap is business-wide, not per person, and blocks an answer now
    # instead of the business's greet daily_cap -- see test_guards.py for the
    # cap split itself.
    add_out_messages(settings, filler['id'], guards.REPLY_CAP, move='nurture')
    assert outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap([inbound('Tell me more.')]),
                                 llm=stub_llm(), now_utc=DAYTIME) == 1
    assert len(smtp.sent) == 1
    assert ('reply_blocked', 'reply_cap') in log_events(settings)
    assert [row['direction'] for row in messages(settings, person['id'])] == ['out', 'in']


def test_a_reply_blocked_by_quiet_hours_is_retried_once_allowed(settings):
    make_business(settings)
    person = make_person(settings, us_state='NY')
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    reply = inbound('Tell me more.')
    # Arrives during NY quiet hours: stored, but no reply is sent yet.
    assert outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap([reply]),
                                 llm=stub_llm(), now_utc=EVENING) == 1
    assert len(smtp.sent) == 1
    assert ('reply_blocked', 'quiet_hours') in log_events(settings)
    assert [row['direction'] for row in messages(settings, person['id'])] == ['out', 'in']

    # Next poll, no new mail, but NY's window is open now: the same inbound
    # message gets its answer, threaded to the original, not lost.
    assert outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap([]),
                                 llm=stub_llm(), now_utc=DAYTIME) == 0
    assert len(smtp.sent) == 2
    stored = messages(settings, person['id'])
    assert [row['direction'] for row in stored] == ['out', 'in', 'out']
    assert stored[-1]['in_reply_to'] == reply['message_id']
    assert smtp.sent[-1]['In-Reply-To'] == reply['message_id']


def test_a_retried_reply_is_never_sent_twice(settings):
    make_business(settings)
    person = make_person(settings, us_state='NY')
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap([inbound('Tell me more.')]),
                          llm=stub_llm(), now_utc=EVENING)
    assert len(smtp.sent) == 1  # blocked by quiet hours

    # Two more polls in the open window, both with no new mail: the dedup
    # (an 'out' row already threads to this 'in' row) keeps it at one answer.
    for _ in range(2):
        outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap([]),
                              llm=stub_llm(), now_utc=DAYTIME)
    assert len(smtp.sent) == 2
    assert [row['direction'] for row in messages(settings, person['id'])] == ['out', 'in', 'out']


def test_a_reply_blocked_by_the_reply_cap_is_retried_once_under_it(settings):
    make_business(settings)
    person = make_person(settings)
    filler = make_person(settings, email='filler@clinic.example', stage='in_progress')
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    add_out_messages(settings, filler['id'], guards.REPLY_CAP, stamp=DAYTIME.isoformat(), move='nurture')
    reply = inbound('Tell me more.')
    assert outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap([reply]),
                                 llm=stub_llm(), now_utc=DAYTIME) == 1
    assert len(smtp.sent) == 1
    assert ('reply_blocked', 'reply_cap') in log_events(settings)

    # A day later (owner's UTC "today" in this fixture), the cap is fresh:
    # yesterday's 60 filler replies no longer count, and the retry goes out.
    next_day = DAYTIME + timedelta(days=1)
    assert outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap([]),
                                 llm=stub_llm(), now_utc=next_day) == 0
    assert len(smtp.sent) == 2
    assert messages(settings, person['id'])[-1]['in_reply_to'] == reply['message_id']


def test_a_stopped_persons_older_pending_reply_is_not_retried(settings):
    make_business(settings)
    person = make_person(settings, us_state='NY')
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap([inbound('Tell me more.', uid=11)]),
                          llm=stub_llm(), now_utc=EVENING)
    assert len(smtp.sent) == 1  # blocked by quiet hours, still pending

    # A later message from the same person opts out before the window opens.
    outreach.poll_replies('biz-1', settings=settings, send=smtp,
                          fetch=fake_imap([inbound('Unsubscribe me.', uid=12)]), llm=stub_llm(), now_utc=EVENING)
    assert people(settings)[0]['stage'] == 'lost'

    # The window opens: the earlier, still-unanswered message is not retried.
    outreach.poll_replies('biz-1', settings=settings, send=smtp, fetch=fake_imap([]), llm=stub_llm(), now_utc=DAYTIME)
    assert len(smtp.sent) == 1


def test_the_first_poll_only_records_where_the_inbox_is(settings):
    make_business(settings)
    make_person(settings)
    smtp = FakeSmtp()
    old = inbound('ancient mail', uid=5)
    assert outreach.poll_replies('biz-1', settings=settings, send=smtp,
                                 fetch=fake_imap([old], newest=5), llm=stub_llm()) == 0
    assert outreach.read_cursor(settings, 'biz-1') == 5
    assert messages(settings) == []


def test_an_unconfigured_mailbox_polls_nothing(settings):
    make_business(settings, imap_host=None)
    make_person(settings)
    assert outreach.poll_replies('biz-1', settings=settings, send=FakeSmtp(),
                                 fetch=fake_imap([inbound('hi')]), llm=stub_llm()) == 0


# --- payment ----------------------------------------------------------------

def test_record_payment_is_the_only_way_to_done(settings):
    make_business(settings)
    person = make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    with connect(settings.db_path) as db:
        db.execute("INSERT INTO messages(id,person_id,direction,subject,body,move,created_at)"
                   " VALUES (?,?,'out','s','b','confirm_need','2026-11-03T12:00:00+00:00')",
                   (str(uuid4()), person['id']))
    outreach.poll_replies('biz-1', settings=settings, send=smtp,
                          fetch=fake_imap([inbound('Sounds great — send me the link.')]),
                          llm=stub_llm(), now_utc=DAYTIME)
    # The offer went out and the link was handed over: that alone is not a payment.
    assert people(settings)[0]['stage'] == 'offer_made'

    outreach.record_payment('biz-1', person['id'], 'lemonsqueezy', settings=settings)
    assert people(settings)[0]['stage'] == 'done'
    assert ('payment_recorded', 'lemonsqueezy') in log_events(settings)


def test_record_payment_is_tenant_scoped(settings):
    make_business(settings)
    make_business(settings, id='biz-2', name='Other')
    person = make_person(settings)
    with pytest.raises(ValueError):
        outreach.record_payment('biz-2', person['id'], 'manual', settings=settings)
    assert people(settings)[0]['stage'] == 'cold'


def test_contract_signatures_stay_callable_without_keywords(settings, monkeypatch):
    """The scheduler calls these with one positional argument and nothing else."""
    monkeypatch.setattr(outreach, '_SETTINGS', settings)
    make_business(settings, imap_host=None, outreach_paused=1)
    assert outreach.send_first_letters('biz-1') == 0
    assert outreach.poll_replies('biz-1') == 0
    with pytest.raises(ValueError):
        outreach.record_payment('biz-1', 'nobody', 'manual')


def test_the_llm_seam_is_the_real_llm_ask():
    """llm.py is merged now: outreach.ask is app.llm.ask itself, not a stand-in."""
    from app import llm
    assert outreach.ask is llm.ask


def test_record_payment_can_join_an_open_transaction(settings):
    """billing.py calls this from inside its own webhook transaction."""
    make_business(settings)
    person = make_person(settings)
    with connect(settings.db_path) as db:
        db.execute('BEGIN IMMEDIATE')
        outreach.record_payment('biz-1', person['id'], 'lemonsqueezy', db=db)
    assert people(settings)[0]['stage'] == 'done'


def test_the_offer_uses_billings_real_payment_link_for(settings):
    """billing.py is merged now: outreach.py calls it through the module
    reference (billing.payment_link_for), not a local stand-in."""
    assert outreach.billing.payment_link_for is not None
    make_business(settings)
    person = make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    with connect(settings.db_path) as db:
        db.execute("INSERT INTO messages(id,person_id,direction,subject,body,move,created_at)"
                   " VALUES (?,?,'out','s','b','confirm_need','2026-11-03T12:00:00+00:00')",
                   (str(uuid4()), person['id']))
    outreach.poll_replies('biz-1', settings=settings, send=smtp,
                          fetch=fake_imap([inbound('Sounds great — send me the link.')]),
                          llm=stub_llm(), now_utc=DAYTIME)
    letter = smtp.bodies[-1]
    # billing.payment_link_for carries custom_data so the webhook can close this exact card.
    assert billing.payment_link_for({'payment_link': 'https://pay.example.com/acme', 'id': 'biz-1'},
                                    person['id']) in letter


# --- the IMAP cursor: stored on businesses, resilient to UIDVALIDITY changes -

def _raw_email(message_id, text='Hello', sender='dana@clinic.example'):
    message = EmailMessage()
    message['From'] = sender
    message['To'] = 'sales@acme.example'
    message['Subject'] = 'Hi'
    message['Message-ID'] = message_id
    message.set_content(text)
    return message.as_bytes()


class _FakeImapClient:
    """A minimal double for imaplib.IMAP4_SSL, enough to drive imap_fetch
    itself (the fake used elsewhere replaces imap_fetch wholesale)."""

    def __init__(self, mail, uidvalidity):
        self._mail, self._uidvalidity = mail, uidvalidity
        self.untagged_responses = {}

    def login(self, user, password):
        pass

    def select(self, name, readonly=True):
        self.untagged_responses['UIDVALIDITY'] = [str(self._uidvalidity).encode()]
        return 'OK', [b'1']

    def uid(self, command, *args):
        if command == 'SEARCH':
            criterion = args[1]
            if criterion in ('ALL', 'SINCE'):
                matched = sorted(self._mail)
            else:  # 'UID <n>:*'
                floor = int(criterion.split()[1].split(':')[0])
                matched = sorted(uid for uid in self._mail if uid >= floor)
            return 'OK', [' '.join(str(uid) for uid in matched).encode()]
        if command == 'FETCH':
            return 'OK', [(b'uid fetch', self._mail[int(args[0])])]
        raise AssertionError(command)

    def logout(self):
        pass


def test_imap_fetch_first_poll_only_records_the_newest_uid(monkeypatch):
    mail = {3: _raw_email('<a@x>'), 7: _raw_email('<b@x>')}
    monkeypatch.setattr(outreach.imaplib, 'IMAP4_SSL', lambda *a, **k: _FakeImapClient(mail, 42))
    target = {'host': 'h', 'port': 993, 'user': 'u', 'password': 'p'}
    messages, newest, uidvalidity = outreach.imap_fetch(target, None, None)
    assert messages == []
    assert (newest, uidvalidity) == (7, 42)


def test_imap_fetch_resumes_from_the_stored_uid(monkeypatch):
    mail = {3: _raw_email('<a@x>'), 7: _raw_email('<b@x>'), 9: _raw_email('<c@x>')}
    monkeypatch.setattr(outreach.imaplib, 'IMAP4_SSL', lambda *a, **k: _FakeImapClient(mail, 42))
    target = {'host': 'h', 'port': 993, 'user': 'u', 'password': 'p'}
    messages, newest, uidvalidity = outreach.imap_fetch(target, 3, 42)
    assert [message['uid'] for message in messages] == [7, 9]
    assert (newest, uidvalidity) == (9, 42)


def test_imap_fetch_rereads_seven_days_when_uidvalidity_changes(monkeypatch):
    # The provider rebuilt the mailbox: UID 2 in this namespace has nothing to
    # do with UID 2 the old namespace already answered, so the UID range is
    # abandoned in favour of a date search.
    mail = {2: _raw_email('<unrelated-to-old-uid-2@x>'), 5: _raw_email('<new@x>')}
    monkeypatch.setattr(outreach.imaplib, 'IMAP4_SSL', lambda *a, **k: _FakeImapClient(mail, 99))
    target = {'host': 'h', 'port': 993, 'user': 'u', 'password': 'p'}
    messages, newest, uidvalidity = outreach.imap_fetch(target, 50, 42)
    assert sorted(message['uid'] for message in messages) == [2, 5]
    assert (newest, uidvalidity) == (5, 99)


def test_poll_replies_persists_the_cursor_on_the_business_row(settings):
    make_business(settings)
    make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    first = smtp.sent[0]['Message-ID']
    outreach.poll_replies('biz-1', settings=settings, send=smtp,
                          fetch=fake_imap([inbound('Hi.', in_reply_to=first, uid=50)], uidvalidity=100),
                          llm=stub_llm())
    with connect(settings.db_path) as db:
        row = db.execute('SELECT imap_last_uid,imap_uidvalidity FROM businesses WHERE id=?', ('biz-1',)).fetchone()
    assert (row['imap_last_uid'], row['imap_uidvalidity']) == (50, 100)


def test_a_mailbox_rebuild_rereads_without_duplicating_the_reply(settings):
    make_business(settings)
    make_person(settings)
    smtp = FakeSmtp()
    outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME)
    first = smtp.sent[0]['Message-ID']
    reply = inbound('Tell me more.', in_reply_to=first, uid=50)
    assert outreach.poll_replies('biz-1', settings=settings, send=smtp,
                                 fetch=fake_imap([reply], uidvalidity=100), llm=stub_llm(), now_utc=DAYTIME) == 1
    assert len(smtp.sent) == 2  # first letter + one reply

    # UIDVALIDITY changed: the provider hands back the SAME message under a
    # new, unrelated UID. It is recognised by Message-ID and not re-answered.
    reread = inbound('Tell me more.', in_reply_to=first, uid=9)
    reread['message_id'] = reply['message_id']
    assert outreach.poll_replies('biz-1', settings=settings, send=smtp,
                                 fetch=fake_imap([reread], uidvalidity=200), llm=stub_llm(), now_utc=DAYTIME) == 0
    assert len(smtp.sent) == 2  # no duplicate reply
    with connect(settings.db_path) as db:
        row = db.execute('SELECT imap_last_uid,imap_uidvalidity FROM businesses WHERE id=?', ('biz-1',)).fetchone()
    assert (row['imap_last_uid'], row['imap_uidvalidity']) == (9, 200)
