"""Two-step sign-in by SMS: the Twilio provider interface, enabling it from
/account, and the new-device challenge at /login. Twilio is mocked -- no
network, and no key is ever created or requested by the app itself."""
import re

from app import account, auth, sms
from app.db import connect, migrate
from test_core import client, form, settings, signup  # noqa: F401


def a_user(settings):
    migrate(settings.db_path)
    return auth.signup(settings, 'a@example.com', 'long password 123', 'Acme')


def enable_twilio(settings):
    settings.values['TWILIO_ACCOUNT_SID'] = 'AC-test'
    settings.values['TWILIO_AUTH_TOKEN'] = 'twilio-token'
    settings.values['TWILIO_FROM'] = '+15005550006'
    return settings


class FakeTwilioClient:
    def __init__(self):
        self.sent = []

    def post(self, url, auth=None, data=None):
        self.sent.append({'url': url, 'auth': auth, 'data': data})

        class R:
            status_code = 201

            def raise_for_status(self):
                pass
        return R()


def user_id_of(settings, email='owner@example.com'):
    with connect(settings.db_path) as db:
        return db.execute('SELECT id FROM users WHERE email=?', (email,)).fetchone()['id']


# --- app/sms.py: provider interface -------------------------------------------------

def test_sms_not_configured_without_all_three_keys(settings):
    assert sms.configured(settings) is False
    settings.values['TWILIO_ACCOUNT_SID'] = 'AC-test'
    settings.values['TWILIO_AUTH_TOKEN'] = 'twilio-token'
    assert sms.configured(settings) is False  # TWILIO_FROM still missing
    enable_twilio(settings)
    assert sms.configured(settings) is True


def test_twilio_send_code_posts_to_the_messages_api(settings):
    enable_twilio(settings)
    fake = FakeTwilioClient()
    twilio = sms.TwilioSms(settings, client=fake)
    twilio.send_code('+15551234567', '482913')
    assert len(fake.sent) == 1
    call = fake.sent[0]
    assert call['url'] == 'https://api.twilio.com/2010-04-01/Accounts/AC-test/Messages.json'
    assert call['auth'] == ('AC-test', 'twilio-token')
    assert call['data']['To'] == '+15551234567' and '482913' in call['data']['Body']


def test_issue_and_verify_code_round_trip(settings):
    uid = a_user(settings)
    with connect(settings.db_path) as db:
        code_id, code = sms.issue_code(db, uid, '+15551234567', 'login')
        assert sms.verify_code(db, code_id, uid, 'wrong-code') is False
        assert sms.verify_code(db, code_id, uid, code) is True
        # used codes do not verify twice
        assert sms.verify_code(db, code_id, uid, code) is False


def test_verify_code_locks_out_after_max_attempts(settings):
    uid = a_user(settings)
    with connect(settings.db_path) as db:
        code_id, code = sms.issue_code(db, uid, '+15551234567', 'login')
        for _ in range(sms.MAX_ATTEMPTS):
            assert sms.verify_code(db, code_id, uid, 'wrong') is False
        assert sms.verify_code(db, code_id, uid, code) is False  # locked out even with the right code


def test_trusted_device_round_trip(settings):
    uid = a_user(settings)
    with connect(settings.db_path) as db:
        assert sms.is_trusted_device(db, uid, 'device-token-abc') is False
        sms.trust_device(db, uid, 'device-token-abc')
        assert sms.is_trusted_device(db, uid, 'device-token-abc') is True
        assert sms.is_trusted_device(db, uid, 'a-different-token') is False
        assert sms.is_trusted_device(db, uid, '') is False


# --- enabling two-step from /account ------------------------------------------------

def test_2fa_button_disabled_until_twilio_is_configured(client, settings):
    signup(client)
    page = client.get('/account').text
    assert 'Coming soon' in page
    assert ' disabled' in page.split('Two-step sign-in')[1].split('</section>')[0]


def test_enabling_2fa_texts_a_code_and_confirming_turns_it_on(client, settings, monkeypatch):
    enable_twilio(settings)
    fake = FakeTwilioClient()
    monkeypatch.setattr(sms, 'provider', lambda s, client=None: sms.TwilioSms(s, client=fake))
    signup(client)
    sent = form(client, '/account', '/account/2fa', phone='+15551234567')
    assert sent.status_code == 303 and '2fa=pending' in sent.headers['location']
    code_id = re.search(r'2fa_code=([\w-]+)', sent.headers['location'])[1]
    assert len(fake.sent) == 1
    code = re.search(r'Evorove code is (\d{6})', fake.sent[0]['data']['Body'])[1]

    page = client.get('/account?2fa=pending&2fa_code=' + code_id).text
    assert 'Code we texted you' in page

    bad = form(client, '/account', '/account/2fa/confirm', code_id=code_id, code='000000')
    assert '2fa_error=1' in bad.headers['location']

    good = form(client, '/account', '/account/2fa/confirm', code_id=code_id, code=code)
    assert good.status_code == 303 and good.headers['location'] == '/account?2fa=enabled'
    page = client.get('/account').text
    assert 'Texting codes to +15551234567' in page

    off = form(client, '/account', '/account/2fa/disable')
    assert off.status_code == 303
    with connect(settings.db_path) as db:
        assert db.execute('SELECT twofa_enabled FROM users').fetchone()[0] == 0


def test_2fa_post_without_twilio_configured_is_refused(client, settings):
    signup(client)
    refused = form(client, '/account', '/account/2fa', phone='+15551234567')
    assert refused.status_code == 503


# --- new-device challenge at /login --------------------------------------------------

def test_login_with_2fa_enabled_challenges_an_untrusted_device(client, settings, monkeypatch):
    enable_twilio(settings)
    fake = FakeTwilioClient()
    monkeypatch.setattr(sms, 'provider', lambda s, client=None: sms.TwilioSms(s, client=fake))
    signup(client)
    uid = user_id_of(settings)
    account.request_2fa_enable(settings, uid, '+15551234567')
    code = re.search(r'Evorove code is (\d{6})', fake.sent[-1]['data']['Body'])[1]
    with connect(settings.db_path) as db:
        code_id = db.execute("SELECT id FROM twofa_codes WHERE user_id=? AND purpose='enable'", (uid,)).fetchone()[0]
    account.confirm_2fa_enable(settings, uid, code_id, code)

    form(client, '/app', '/logout')
    fake.sent.clear()
    challenged = form(client, '/login', email='owner@example.com', password='long password 123')
    assert challenged.status_code == 303 and '/login/2fa?token=' in challenged.headers['location']
    assert len(fake.sent) == 1
    login_code = re.search(r'Evorove code is (\d{6})', fake.sent[0]['data']['Body'])[1]
    token = challenged.headers['location'].split('token=')[1]

    wrong = form(client, '/login/2fa', '/login/2fa', token=token, code='000000')
    assert '/login/2fa?token=' in wrong.headers['location'] and 'error=1' in wrong.headers['location']

    verified = form(client, '/login/2fa', '/login/2fa', token=token, code=login_code)
    assert verified.status_code == 303 and verified.headers['location'] == '/app'
    assert 'evorove_device' in verified.cookies

    # a second login from the now-trusted device skips the challenge
    form(client, '/app', '/logout')
    fake.sent.clear()
    again = form(client, '/login', email='owner@example.com', password='long password 123')
    assert again.status_code == 303 and again.headers['location'] == '/app'
    assert len(fake.sent) == 0


def test_login_without_2fa_enabled_is_unaffected(client, settings):
    enable_twilio(settings)
    signup(client)
    form(client, '/app', '/logout')
    page = form(client, '/login', email='owner@example.com', password='long password 123')
    assert page.status_code == 303 and page.headers['location'] == '/app'
