"""Business setup: niche and keywords, lead limit, Other email, Help me write,
the Agent switch and the search bridge from keywords."""
import asyncio
import json
from datetime import datetime, timezone

import pytest

from app import board, business_setup, scheduler, search
from app.db import connect
from test_core import client, settings, signup, form, business, enable_ai

ADDRESS = '12 Main Street, Austin TX 78701'


def save(client, **fields):
    return form(client, '/app/settings', **({'postal_address': ADDRESS, 'keywords': ''} | fields))


def keywords(settings):
    return json.loads(business(settings)['search_keywords'] or '[]')


def make_pro(settings):
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET plan='pro',subscription_status='active'")


@pytest.fixture
def mail_ok(monkeypatch):
    calls = []
    monkeypatch.setattr(business_setup, 'check_smtp', lambda *args: calls.append(('smtp',) + args))
    monkeypatch.setattr(business_setup, 'check_imap', lambda *args: calls.append(('imap',) + args))
    return calls


# --- industry (NAICS) and keywords ---------------------------------------------------

JANITORIAL = '561720'  # Janitorial Services
PACKAGING = '561910'  # Packaging and Labeling Services
WEB_DEV = '541511'  # Custom Computer Programming Services


def test_naics_tree_and_search_require_login(client):
    assert client.get('/app/settings/naics/tree').status_code == 303
    assert client.get('/app/settings/naics/search', params={'q': 'janitorial'}).status_code == 303
    assert client.get(f'/app/settings/naics/{JANITORIAL}/keywords').status_code == 303


def test_naics_keyword_defaults_are_insufficient_data_until_the_parser_pushes_them(client):
    signup(client)
    assert client.get(f'/app/settings/naics/{JANITORIAL}/keywords').json() == {'keywords': None}


def test_naics_tree_and_search_are_served_for_the_picker(client):
    signup(client)
    tree = client.get('/app/settings/naics/tree').json()
    assert any(sector['code'] == '56' for sector in tree)  # Administrative and Support Services
    hits = client.get('/app/settings/naics/search', params={'q': 'janitorial'}).json()
    assert any(hit['code'] == JANITORIAL for hit in hits)
    assert 'Services to Buildings' in hits[0]['path']
    assert client.get('/app/settings/naics/search', params={'q': ''}).json() == []


def test_choosing_an_industry_saves_the_6_digit_code_and_renders_its_leaf_label(client, settings):
    signup(client)
    assert save(client, niche=JANITORIAL, keywords='office cleaning').status_code == 303
    assert business(settings)['niche'] == JANITORIAL
    page = client.get('/app/settings').text
    assert 'value="' + JANITORIAL + '"' in page
    assert '>Janitorial Services<' in page  # leaf only, not the full parent chain
    assert business_setup.naics.path_label(JANITORIAL) not in page
    # Janitorial Services' own industry-group parent shares its name -- no second line to duplicate it.
    assert business_setup.naics.parent_label(JANITORIAL) == 'Janitorial Services'
    assert page.count('Janitorial Services') == 1


def test_an_industry_whose_parent_differs_shows_one_small_parent_line(client, settings):
    potato_farming = '111211'
    signup(client)
    assert save(client, niche=potato_farming, keywords='potatoes').status_code == 303
    page = client.get('/app/settings').text
    assert '>Potato Farming<' in page
    assert business_setup.naics.parent_label(potato_farming) == 'Vegetable and Melon Farming'
    assert 'Vegetable and Melon Farming' in page


def test_an_industry_must_be_a_real_6_digit_leaf_code(client, settings):
    signup(client)
    assert save(client, niche='56').status_code == 400  # a sector, not a national industry
    assert save(client, niche='not-a-code').status_code == 400
    assert business(settings)['niche'] is None


def test_keywords_add_remove_and_case_insensitive_duplicates(client, settings):
    signup(client)
    assert save(client, niche=PACKAGING,
                keywords='shipping boxes\nCustom Packaging\n custom   packaging \nmailer boxes').status_code == 303
    assert keywords(settings) == ['shipping boxes', 'Custom Packaging', 'mailer boxes']
    # Removing a chip posts the list without it.
    assert save(client, niche=PACKAGING, keywords='mailer boxes').status_code == 303
    assert keywords(settings) == ['mailer boxes']
    # The Add field without JavaScript appends one keyword, still de-duplicated.
    assert save(client, niche=PACKAGING, keywords='mailer boxes', add_keyword='Pallet wrap').status_code == 303
    assert save(client, niche=PACKAGING, keywords='mailer boxes\nPallet wrap', add_keyword='PALLET WRAP').status_code == 303
    assert keywords(settings) == ['mailer boxes', 'Pallet wrap']
    # <noscript> textarea wins over the hidden field when it is posted.
    assert save(client, keywords='ignored', keywords_text='one keyword\ntwo keyword').status_code == 303
    assert keywords(settings) == ['one keyword', 'two keyword']


def test_keyword_limits(client, settings):
    signup(client)
    fifty = '\n'.join(f'keyword {number}' for number in range(50))
    assert save(client, keywords=fifty).status_code == 303
    assert len(keywords(settings)) == 50
    assert save(client, keywords=fifty + '\nkeyword 50').status_code == 400
    assert save(client, keywords=fifty, add_keyword='one more').status_code == 400
    assert save(client, keywords=fifty + '\nKEYWORD 1').status_code == 303  # a duplicate is not a 51st
    assert save(client, keywords='a').status_code == 400
    assert save(client, keywords='x' * 61).status_code == 400
    assert save(client, keywords='ab\n' + 'x' * 60).status_code == 303
    assert keywords(settings) == ['ab', 'x' * 60]


# --- lead limit ----------------------------------------------------------------------

def test_lead_limit_is_disabled_and_ignored_on_starter(client, settings):
    signup(client)
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET plan='starter',subscription_status='active'")
    page = client.get('/app/settings').text
    field = page.split('id="lead-limit"')[1].split('>')[0]
    assert 'disabled' in field
    assert 'Lead search is included in Pro' in page
    assert save(client, lead_limit='25').status_code == 303
    assert business(settings)['lead_limit'] is None


def test_lead_limit_on_pro_is_one_to_a_thousand(client, settings):
    signup(client)
    make_pro(settings)
    page = client.get('/app/settings').text
    assert 'disabled' not in page.split('id="lead-limit"')[1].split('>')[0]
    assert 'max="1000"' in page
    for value in ('1', '1000', '250'):
        assert save(client, lead_limit=value).status_code == 303
        assert business(settings)['lead_limit'] == int(value)
    for value in ('0', '1001', '-5', '2.5', 'many'):
        assert save(client, lead_limit=value).status_code == 400, value
    assert business(settings)['lead_limit'] == 250
    assert save(client, lead_limit='').status_code == 303
    assert business(settings)['lead_limit'] is None


def test_scheduler_daily_search_cap_is_unchanged():
    # lead_limit is only stored in this change; search still finds up to 20 a day.
    import inspect
    assert 'max(0, 20 - used)' in inspect.getsource(scheduler.Scheduler.execute)


# --- Other email -----------------------------------------------------------------------

@pytest.mark.parametrize('address,smtp,imap', [
    ('me@yahoo.com', ('smtp.mail.yahoo.com', 587), ('imap.mail.yahoo.com', 993)),
    ('me@icloud.com', ('smtp.mail.me.com', 587), ('imap.mail.me.com', 993)),
    ('me@me.com', ('smtp.mail.me.com', 587), ('imap.mail.me.com', 993)),
    ('me@mac.com', ('smtp.mail.me.com', 587), ('imap.mail.me.com', 993)),
    ('Me@Zoho.com', ('smtp.zoho.com', 587), ('imap.zoho.com', 993)),
    ('me@zohomail.com', ('smtp.zoho.com', 587), ('imap.zoho.com', 993)),
])
def test_other_email_detects_provider_checks_and_saves(client, settings, mail_ok, address, smtp, imap):
    signup(client)
    response = form(client, '/app/settings', '/app/settings/other-email', email=address, app_password='app-pass')
    assert response.status_code == 303 and 'mailbox=connected' in response.headers['location']
    login = address.lower()
    assert mail_ok == [('smtp', *smtp, login, 'app-pass'), ('imap', *imap, login, 'app-pass')]
    row = business(settings)
    assert (row['smtp_host'], row['smtp_port'], row['smtp_user']) == (*smtp, login)
    assert (row['imap_host'], row['imap_port'], row['imap_user']) == (*imap, login)
    page = client.get('/app/settings').text
    assert f'Connected: {login}' in page
    assert 'action="/app/settings/other-email/disconnect"' in page
    assert '>Gmail<' not in page


@pytest.mark.parametrize('address,message', [
    ('me@gmail.com', 'Use Connect Gmail for this address'),
    ('me@googlemail.com', 'Use Connect Gmail for this address'),
    ('me@company.example', 'We couldn&#39;t detect your email provider&#39;s settings. Contact support.'),
])
def test_other_email_refuses_gmail_and_unknown_domains(client, settings, mail_ok, address, message):
    signup(client)
    response = form(client, '/app/settings', '/app/settings/other-email', email=address, app_password='app-pass')
    assert response.status_code == 303
    page = client.get(response.headers['location']).text
    assert message in page
    assert mail_ok == []
    assert business(settings)['smtp_host'] is None
    # Host and port are never asked for.
    assert 'name="smtp_host"' not in page and 'name="smtp_port"' not in page and 'Port' not in page


def test_other_email_saves_nothing_when_sign_in_fails(client, settings, monkeypatch):
    import imaplib
    import smtplib
    signup(client)
    seen = {}

    class RefusingSMTP:
        def __init__(self, host, port, timeout):
            seen['smtp'] = (host, port, timeout)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return None
        def starttls(self, context):
            return None
        def login(self, user, password):
            raise smtplib.SMTPAuthenticationError(535, b'bad credentials')
        def quit(self):
            return None

    monkeypatch.setattr(business_setup.smtplib, 'SMTP', RefusingSMTP)
    monkeypatch.setattr(business_setup.imaplib, 'IMAP4_SSL', lambda *a, **k: pytest.fail('IMAP after SMTP failed'))
    response = form(client, '/app/settings', '/app/settings/other-email', email='me@yahoo.com', app_password='wrong')
    page = client.get(response.headers['location']).text
    assert 'Could not sign in with this app password' in page
    assert seen['smtp'] == ('smtp.mail.yahoo.com', 587, 15)
    row = business(settings)
    assert row['smtp_host'] is None and row['smtp_password_enc'] is None and row['mailbox_generation'] == 0

    class Smtp(RefusingSMTP):
        def login(self, user, password):
            return None

    class RefusingIMAP:
        def __init__(self, host, port, ssl_context=None, timeout=None):
            seen['imap'] = (host, port, timeout)
        def login(self, user, password):
            raise imaplib.IMAP4.error('AUTHENTICATIONFAILED')
        def logout(self):
            return None

    monkeypatch.setattr(business_setup.smtplib, 'SMTP', Smtp)
    monkeypatch.setattr(business_setup.imaplib, 'IMAP4_SSL', RefusingIMAP)
    response = form(client, '/app/settings', '/app/settings/other-email', email='me@yahoo.com', app_password='wrong')
    assert 'Could not sign in with this app password' in client.get(response.headers['location']).text
    assert seen['imap'] == ('imap.mail.yahoo.com', 993, 15)
    assert business(settings)['smtp_host'] is None


def test_other_email_disconnect_clears_the_mailbox(client, settings, mail_ok):
    signup(client)
    form(client, '/app/settings', '/app/settings/other-email', email='me@yahoo.com', app_password='app-pass')
    generation = business(settings)['mailbox_generation']
    response = form(client, '/app/settings', '/app/settings/other-email/disconnect')
    assert response.status_code == 303
    row = business(settings)
    assert all(row[key] is None for key in ('smtp_host', 'smtp_port', 'smtp_user', 'smtp_password_enc',
                                            'imap_host', 'imap_port', 'imap_user', 'imap_password_enc'))
    assert row['mailbox_generation'] == generation + 1
    assert '>Gmail<' in client.get('/app/settings').text


def test_sender_name_and_company_contacts_save(client, settings):
    signup(client)
    assert save(client, sender_name='Ana at Acme', company_phone='+1 (512) 555-0100',
                company_website='acme.example').status_code == 303
    row = business(settings)
    assert (row['sender_name'], row['company_phone'], row['company_website']) == (
        'Ana at Acme', '+1 (512) 555-0100', 'https://acme.example')


def test_company_name_saves_and_an_unrelated_save_leaves_it_alone(client, settings):
    # 2026-12 redesign: "Company name" is a new editable field over businesses.name.
    signup(client)
    assert save(client, name='Lone Star Cleaning Co').status_code == 303
    assert business(settings)['name'] == 'Lone Star Cleaning Co'
    assert save(client, sender_name='Ana').status_code == 303
    assert business(settings)['name'] == 'Lone Star Cleaning Co'
    assert save(client, name='').status_code == 400


# --- pricing rule + service area ---------------------------------------------------------

def test_pricing_rule_and_service_area_save(client, settings):
    signup(client)
    assert save(client, price_rule_unit='sq_ft', price_rule_amount='0.12', price_rule_minimum='50',
                service_area='Austin metro, including Round Rock').status_code == 303
    row = business(settings)
    assert json.loads(row['price_rule']) == {'unit': 'sq_ft', 'price_per_unit': 0.12, 'minimum': 50.0}
    assert row['service_area'] == 'Austin metro, including Round Rock'


def test_pricing_rule_clears_when_left_blank(client, settings):
    signup(client)
    save(client, price_rule_unit='hour', price_rule_amount='40')
    assert business(settings)['price_rule'] is not None
    assert save(client, price_rule_unit='', price_rule_amount='', service_area='').status_code == 303
    row = business(settings)
    assert row['price_rule'] is None
    assert row['service_area'] is None


def test_an_unrelated_save_leaves_price_rule_and_service_area_alone(client, settings):
    # 2026-12 redesign: Settings no longer has Pricing & service area fields, so
    # saving any other part of the shared form must never touch either column.
    signup(client)
    save(client, price_rule_unit='hour', price_rule_amount='40', service_area='Austin metro')
    before = business(settings)
    assert before['price_rule'] is not None and before['service_area'] == 'Austin metro'
    assert save(client, sender_name='Ana').status_code == 303
    after = business(settings)
    assert after['price_rule'] == before['price_rule']
    assert after['service_area'] == 'Austin metro'


@pytest.mark.parametrize('fields,message', [
    ({'price_rule_amount': '12'}, 'pricing unit'),
    ({'price_rule_unit': 'sq_ft'}, 'Enter a price'),
    ({'price_rule_unit': 'sq_ft', 'price_rule_amount': '-5'}, 'between 0 and'),
    ({'price_rule_unit': 'bogus', 'price_rule_amount': '5'}, 'pricing unit'),
])
def test_pricing_rule_rejects_incomplete_or_invalid_input(client, settings, fields, message):
    signup(client)
    response = save(client, **fields)
    assert response.status_code == 400
    assert message in response.text
    assert business(settings)['price_rule'] is None


def test_service_area_over_the_limit_is_rejected(client, settings):
    signup(client)
    response = save(client, service_area='x' * 501)
    assert response.status_code == 400
    assert business(settings)['service_area'] is None


# --- welcome email + Help me write -----------------------------------------------------------

def test_welcome_email_saves_up_to_3000_characters(client, settings):
    signup(client)
    text = 'Hi {first_name},\r\n\r\n' + 'a' * 2980
    assert save(client, welcome_email=text).status_code == 303
    assert business(settings)['welcome_email'] == text.replace('\r\n', '\n')
    page = client.get('/app/settings').text
    assert 'You can use {first_name} and {company}.' in page
    assert save(client, welcome_email='').status_code == 303
    assert business(settings)['welcome_email'] is None


def test_help_me_write_fills_the_textarea_and_saves_nothing(client, settings, monkeypatch):
    signup(client)
    enable_ai(settings)
    save(client, niche=JANITORIAL, welcome_email='Old saved text')
    calls = []

    def fake_ask(system, user, *, schema=None, purpose, business_id, **kwargs):
        calls.append({'system': system, 'user': user, 'purpose': purpose})
        return {'body': 'Hi {first_name}, a short <draft> about office cleaning.'}
    monkeypatch.setattr('app.llm.ask', fake_ask)
    page = client.get('/app/settings').text
    assert 'hx-post="/app/settings/welcome-draft"' in page
    response = form(client, '/app/settings', '/app/settings/welcome-draft', welcome_email='My rough idea',
                    niche=JANITORIAL, keywords='office cleaning\njanitorial services')
    assert response.status_code == 200
    assert 'id="welcome-box"' in response.text
    assert 'Hi {first_name}, a short &lt;draft&gt; about office cleaning.</textarea>' in response.text
    assert calls[0]['purpose'] == 'welcome_draft'
    assert 'NICHE: Janitorial Services' in calls[0]['user']
    assert 'KEYWORDS: office cleaning, janitorial services' in calls[0]['user']
    assert 'My rough idea' in calls[0]['user']
    for rule in ('120 words', 'prices', 'discounts', 'guarantees', 'links', '{first_name}'):
        assert rule in calls[0]['system']
    assert business(settings)['welcome_email'] == 'Old saved text'


# --- Agent on / off --------------------------------------------------------------------

def test_agent_switch_changes_outreach_paused(client, settings):
    # The toggle now lives in the sidebar card (app_frame.html), shown on every
    # cabinet page, not just Settings.
    signup(client)
    assert business(settings)['outreach_paused'] == 1
    page = client.get('/app/settings').text
    assert 'role="switch" aria-checked="false"' in page
    save(client)
    assert form(client, '/app/settings', '/app/settings/agent', agent='on').status_code == 303
    assert business(settings)['outreach_paused'] == 0
    page = client.get('/app/settings').text
    assert 'role="switch" aria-checked="true"' in page
    assert form(client, '/app/settings', '/app/settings/agent', agent='off').status_code == 303
    assert business(settings)['outreach_paused'] == 1
    assert form(client, '/app/settings', '/app/settings/agent', agent='maybe').status_code == 400
    # The CSRF token is required.
    assert client.post('/app/settings/agent', data={'agent': 'on'}).status_code == 403


def test_agent_switch_redirects_back_to_where_it_was_submitted_from(client, settings):
    signup(client)
    save(client)
    response = form(client, '/app/base', '/app/settings/agent', agent='on', next='/app/base')
    assert response.status_code == 303 and response.headers['location'].startswith('/app/base')
    # An off-site or scheme-qualified next is never followed.
    for bad_next in ('//evil.example', 'https://evil.example/x', 'not-a-path'):
        response = form(client, '/app/base', '/app/settings/agent', agent='off', next=bad_next)
        assert response.headers['location'].startswith('/app/settings')


def test_agent_cannot_turn_on_without_a_mailing_address(client, settings):
    signup(client)
    assert save(client, postal_address='').status_code == 303
    page = client.get('/app/settings').text
    switch = page.split('role="switch"')[1].split('>')[0]
    assert 'disabled' in switch
    assert 'Add your mailing address to start' in page
    assert form(client, '/app/settings', '/app/settings/agent', agent='on').status_code == 400
    assert business(settings)['outreach_paused'] == 1


def test_scheduler_tick_follows_the_agent_switch(client, settings, monkeypatch):
    signup(client)
    bid = business(settings)['id']
    make_pro(settings)
    enable_ai(settings, bid)
    save(client)
    jobs = scheduler.Scheduler(settings)
    dispatched = []
    monkeypatch.setattr(jobs, 'dispatch', lambda *args: dispatched.append(args))
    afternoon = datetime(2026, 11, 3, 18, 0, tzinfo=timezone.utc)
    form(client, '/app/settings', '/app/settings/agent', agent='off')
    client.portal.call(jobs.tick, afternoon)
    assert [args for args in dispatched if args[0] == bid] == []
    form(client, '/app/settings', '/app/settings/agent', agent='on')
    client.portal.call(jobs.tick, afternoon)
    assert {args[1] for args in dispatched if args[0] == bid} == {'search', 'send', 'poll', 'follow_up'}


# --- search bridge ------------------------------------------------------------------------

def test_search_text_prefers_brief_then_niche_keywords():
    assert board.search_text({'brief': ' US dentists ', 'niche': WEB_DEV,
                              'search_keywords': '["a b"]'}) == 'US dentists'
    assert board.search_text({'brief': '', 'niche': WEB_DEV,
                              'search_keywords': '["website redesign", "online store"]'}) == \
        'Custom Computer Programming Services: website redesign, online store'
    assert board.search_text({'brief': None, 'niche': None, 'search_keywords': '["roofers"]'}) == 'roofers'
    assert board.search_text({'brief': '', 'niche': WEB_DEV, 'search_keywords': None}) == ''
    rows = search.materials_for({'brief': '', 'offer_text': '', 'niche': PACKAGING,
                                 'search_keywords': '["shipping boxes"]'})
    assert rows == [('brief', 'Packaging and Labeling Services: shipping boxes')]


def test_find_people_works_from_keywords_without_a_brief(client, settings, monkeypatch):
    signup(client)
    bid = business(settings)['id']
    make_pro(settings)
    enable_ai(settings, bid)
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET brief=''")
    response = form(client, '/app', '/app/find-people')
    assert response.status_code == 400 and 'Choose your niche and keywords in Settings first' in response.text
    assert 'Choose your niche and keywords' in client.get('/app').text
    save(client, niche=JANITORIAL, keywords='office cleaning')
    assert '>Find people</button>' in client.get('/app').text
    called = []
    monkeypatch.setattr(scheduler.search, 'run_search', lambda business_id: called.append(business_id) or [])
    assert form(client, '/app', '/app/find-people').status_code == 303

    async def finish():
        await asyncio.gather(*list(client.app.state.scheduler.tasks))
    client.portal.call(finish)
    assert called == [bid]
    monkeypatch.setattr('app.main.search.run_search', lambda *a, **k: [])
    assert form(client, '/app/search-preview').status_code == 303
