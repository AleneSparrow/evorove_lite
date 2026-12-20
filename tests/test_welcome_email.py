"""The owner's welcome email goes out as the first letter; an empty one keeps the old letter."""
from app import outreach
from app.db import connect
from test_guards import settings, make_business, make_person, DAYTIME
from test_outreach import FakeSmtp

WELCOME = 'Hi {first_name},\n\nI saw what {company} is building and had one idea.\n\nWorth a chat?'


def test_welcome_email_is_the_first_letter_with_placeholders_and_footer(settings):
    make_business(settings, welcome_email=WELCOME)
    person = make_person(settings)  # Dana Reed at Reed Dental
    smtp = FakeSmtp()
    assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME) == 1
    body = smtp.bodies[0]
    assert body.startswith('Hi Dana,\n\nI saw what Reed Dental is building and had one idea.\n\nWorth a chat?')
    assert '{first_name}' not in body and '{company}' not in body
    # Footer and one-click unsubscribe headers are added by code, exactly as before.
    assert '\n--\nAlena\n100 Main Street, Austin, TX 78701\nUnsubscribe: https://testserver/unsubscribe/' in body
    message = smtp.sent[0]
    assert message['List-Unsubscribe'].startswith('<https://testserver/unsubscribe/')
    assert message['List-Unsubscribe-Post'] == 'List-Unsubscribe=One-Click'
    # The subject keeps its old logic.
    assert message['Subject'] == 'A note for Dana'
    with connect(settings.db_path) as db:
        stored = db.execute("SELECT body,move FROM messages WHERE person_id=?", (person['id'],)).fetchone()
    assert stored['move'] == 'greet' and stored['body'] == body


def test_welcome_email_without_name_or_company(settings):
    make_business(settings, welcome_email='Hi {first_name}, a quick note for the team at {company} today.')
    make_person(settings, name='', company='')
    smtp = FakeSmtp()
    assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME) == 1
    first_line = smtp.bodies[0].split('\n')[0]
    assert first_line == 'Hi there, a quick note for the team at today.'
    assert '  ' not in first_line
    assert smtp.sent[0]['Subject'] == 'A note from Acme'


def test_empty_welcome_email_keeps_the_old_first_letter(settings):
    for blank in (None, '', '   \n  '):
        with connect(settings.db_path) as db:
            db.execute('DELETE FROM messages')
            db.execute('DELETE FROM mailbox_sends')
            db.execute('DELETE FROM people')
            db.execute('DELETE FROM provider_keys')
            db.execute('DELETE FROM businesses')
        make_business(settings, welcome_email=blank)
        make_person(settings)
        smtp = FakeSmtp()
        assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME) == 1
        paragraphs = [block.strip() for block in smtp.bodies[0].split('\n\n') if block.strip()]
        assert paragraphs[:2] == ['Hi Dana,', 'Something I noticed: front desk returns calls two days late.']


def test_welcome_email_respects_the_same_guards(settings):
    # Paused outreach still sends nothing, welcome email or not.
    make_business(settings, welcome_email=WELCOME, outreach_paused=1)
    make_person(settings)
    smtp = FakeSmtp()
    assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME) == 0
    assert smtp.sent == []
