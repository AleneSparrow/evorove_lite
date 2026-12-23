"""Outlook / Microsoft 365 mailbox through Microsoft Graph: mocked HTTP, no network."""
import base64
from email import message_from_bytes, policy
from email.message import EmailMessage
from urllib.parse import parse_qs, urlparse

from app import guards, outlook, outreach
from app.db import connect, now
from app.settings import decrypt_secret, encrypt_secret
from test_core import client, form, signup  # noqa: F401
from test_guards import DAYTIME, make_business, make_person, settings  # noqa: F401
from test_outreach import stub_llm, messages


class FakeResponse:
    def __init__(self, status, payload=None, content=b''):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.content = content or (b'{}' if payload is not None else b'')

    def json(self):
        return self._payload


class FakeMicrosoft:
    """Enough of the Microsoft identity platform and Graph for connect, send and read."""

    def __init__(self):
        self.calls = []
        self.email = 'sales@contoso.example'
        self.sent = []
        self.inbox = []          # [{'id', 'receivedDateTime', 'raw'}]
        self.fail_refresh = False
        self.rotate_to = None

    def __call__(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if url == outlook.TOKEN_URL:
            data = kwargs.get('data') or {}
            assert data['scope'] == outlook.SCOPE_STRING
            if data.get('grant_type') == 'refresh_token':
                if self.fail_refresh:
                    return FakeResponse(400, {'error': 'invalid_grant',
                                              'error_description': 'AADSTS70000: The grant is expired.'})
                payload = {'access_token': 'access-2', 'expires_in': 3600}
                if self.rotate_to:
                    payload['refresh_token'] = self.rotate_to
                return FakeResponse(200, payload)
            assert data['grant_type'] == 'authorization_code' and data['code_verifier']
            return FakeResponse(200, {'access_token': 'access-1', 'refresh_token': 'ms-refresh', 'expires_in': 3600})
        if url == outlook.GRAPH:
            return FakeResponse(200, {'mail': self.email, 'userPrincipalName': self.email})
        if url == outlook.GRAPH + '/sendMail':
            assert method == 'POST' and kwargs['headers']['Content-Type'] == 'text/plain'
            parsed = message_from_bytes(base64.b64decode(kwargs['content']), policy=policy.default)
            self.sent.append(parsed)
            return FakeResponse(202)
        if url == outlook.GRAPH + '/mailFolders/inbox/messages':
            cursor = kwargs['params']['$filter'].split(' gt ')[1]
            items = [{'id': item['id'], 'receivedDateTime': item['receivedDateTime'], 'isDraft': False}
                     for item in self.inbox if item['receivedDateTime'] > cursor]
            return FakeResponse(200, {'value': items})
        if url.startswith(outlook.GRAPH + '/messages/') and url.endswith('/$value'):
            message_id = url[len(outlook.GRAPH + '/messages/'):-len('/$value')]
            return FakeResponse(200, None, content=next(i['raw'] for i in self.inbox if i['id'] == message_id))
        raise AssertionError(method + ' ' + url)


def enable_microsoft(settings):
    outlook._ACCESS.clear()
    settings.values['MS_CLIENT_ID'] = 'ms-client-id'
    settings.values['MS_CLIENT_SECRET'] = 'ms-client-secret'
    return settings


def outlook_business(settings, **over):
    fields = dict(
        smtp_host=None, smtp_user=None, smtp_password_enc=None,
        imap_host=None, imap_user=None, imap_password_enc=None,
        outlook_address='sales@contoso.example', outlook_status='connected',
        outlook_refresh_token_enc=encrypt_secret(settings, 'ms-refresh', outlook.REFRESH_PURPOSE),
        outlook_cursor='2026-11-01T00:00:00Z', outreach_paused=0)
    fields.update(over)
    return make_business(settings, **fields)


def add_owner(settings, email='owner@example.com'):
    with connect(settings.db_path) as db:
        db.execute('INSERT INTO users(id,email,password_hash,business_id,role,created_at) VALUES (?,?,?,?,?,?)',
                   ('user-1', email, 'x', 'biz-1', 'owner', now()))


def raw_reply(text, *, in_reply_to, message_id='<reply-1@clinic.example>', sender='dana@clinic.example'):
    message = EmailMessage()
    message['From'] = 'Dana Reed <' + sender + '>'
    message['To'] = 'sales@contoso.example'
    message['Subject'] = 'Re: A note for Dana'
    message['Message-ID'] = message_id
    message['In-Reply-To'] = in_reply_to
    message['References'] = in_reply_to
    message.set_content(text)
    return message.as_bytes()


def business_row(settings):
    with connect(settings.db_path) as db:
        return dict(db.execute('SELECT * FROM businesses').fetchone())


# --- connect -------------------------------------------------------------------------

def test_outlook_tile_always_visible_but_only_working_when_microsoft_keys_are_set(client, settings):
    signup(client)
    email_block = client.get('/app/settings').text.split('id="your-mailbox"')[1].split('<b>Calendar</b>')[0]
    assert '>Outlook<' in email_block
    assert 'action="/app/settings/outlook/connect"' not in email_block
    assert 'data-unavailable' in email_block
    enable_microsoft(settings)
    page = client.get('/app/settings').text
    assert 'action="/app/settings/outlook/connect"' in page and '>Outlook<' in page


def test_connect_redirects_to_common_tenant_with_mail_scopes_and_pkce(client, settings):
    enable_microsoft(settings)
    signup(client)
    response = form(client, '/app/settings', '/app/settings/outlook/connect')
    assert response.status_code == 303
    location = response.headers['location']
    assert location.startswith('https://login.microsoftonline.com/common/oauth2/v2.0/authorize?')
    query = parse_qs(urlparse(location).query)
    assert query['scope'][0].split() == ['offline_access', 'Mail.Send', 'Mail.Read', 'User.Read']
    assert query['redirect_uri'] == ['https://testserver/app/settings/outlook/callback']
    assert query['client_id'] == ['ms-client-id']
    assert query['code_challenge_method'] == ['S256'] and query['code_challenge'][0]
    cookies = response.headers.get_list('set-cookie')
    assert any(c.startswith(outlook.STATE_COOKIE + '=') for c in cookies)
    assert any(c.startswith(outlook.PKCE_COOKIE + '=') for c in cookies)


def test_connect_without_microsoft_env_fails_closed(client):
    signup(client)
    assert form(client, '/app/settings', '/app/settings/outlook/connect').status_code == 503


def test_callback_stores_encrypted_refresh_token_and_shows_connected(client, settings, monkeypatch):
    enable_microsoft(settings)
    signup(client)
    microsoft = FakeMicrosoft()
    monkeypatch.setattr(outlook, 'http_request', microsoft)
    start = form(client, '/app/settings', '/app/settings/outlook/connect')
    state = parse_qs(urlparse(start.headers['location']).query)['state'][0]
    response = client.get('/app/settings/outlook/callback', params={'code': 'auth-code', 'state': state})
    assert response.status_code == 303 and 'outlook=connected' in response.headers['location']
    row = business_row(settings)
    assert row['outlook_address'] == 'sales@contoso.example' and row['outlook_status'] == 'connected'
    assert 'ms-refresh' not in row['outlook_refresh_token_enc']
    assert decrypt_secret(settings, row['outlook_refresh_token_enc'], outlook.REFRESH_PURPOSE) == 'ms-refresh'
    assert row['mailbox_generation'] == 1
    page = client.get('/app/settings').text
    assert 'Connected: sales@contoso.example' in page
    assert 'action="/app/settings/outlook/disconnect"' in page
    assert row['outlook_refresh_token_enc'] not in page


def test_callback_with_wrong_state_stores_nothing(client, settings, monkeypatch):
    enable_microsoft(settings)
    signup(client)
    microsoft = FakeMicrosoft()
    monkeypatch.setattr(outlook, 'http_request', microsoft)
    form(client, '/app/settings', '/app/settings/outlook/connect')
    response = client.get('/app/settings/outlook/callback', params={'code': 'auth-code', 'state': 'forged'})
    assert response.status_code == 303 and 'outlook=error' in response.headers['location']
    assert business_row(settings)['outlook_status'] is None
    assert not any(url == outlook.TOKEN_URL for _, url, _ in microsoft.calls)
    # A cancelled consent screen comes back with ?error=.
    response = client.get('/app/settings/outlook/callback', params={'error': 'access_denied'})
    assert 'outlook=error' in response.headers['location']


def test_disconnect_clears_outlook(client, settings, monkeypatch):
    enable_microsoft(settings)
    signup(client)
    monkeypatch.setattr(outlook, 'http_request', FakeMicrosoft())
    start = form(client, '/app/settings', '/app/settings/outlook/connect')
    state = parse_qs(urlparse(start.headers['location']).query)['state'][0]
    client.get('/app/settings/outlook/callback', params={'code': 'auth-code', 'state': state})
    assert form(client, '/app/settings', '/app/settings/outlook/disconnect').status_code == 303
    row = business_row(settings)
    assert row['outlook_status'] is None and row['outlook_refresh_token_enc'] is None
    assert row['mailbox_generation'] == 2
    assert '>Outlook<' in client.get('/app/settings').text


# --- send and read -------------------------------------------------------------------

def test_first_letter_goes_out_through_graph_sendmail(settings, monkeypatch):
    enable_microsoft(settings)
    microsoft = FakeMicrosoft()
    monkeypatch.setattr(outlook, 'http_request', microsoft)
    outlook_business(settings)
    person = make_person(settings)
    assert guards.can_send('biz-1', person['email'], DAYTIME, settings=settings)[0] is True
    assert outreach.send_first_letters('biz-1', settings=settings, now_utc=DAYTIME) == 1
    message = microsoft.sent[0]
    assert message['From'] == 'Alena <sales@contoso.example>'
    assert message['To'] == 'dana@clinic.example'
    assert guards.unsubscribe_url(settings, 'biz-1', person['id']) in message['List-Unsubscribe']
    assert message['List-Unsubscribe-Post'] == 'List-Unsubscribe=One-Click'
    stored = messages(settings, person['id'])
    assert stored[0]['smtp_message_id'] == message['Message-ID']


def test_reply_is_read_into_the_same_card_and_answered_in_thread(settings, monkeypatch):
    enable_microsoft(settings)
    microsoft = FakeMicrosoft()
    monkeypatch.setattr(outlook, 'http_request', microsoft)
    outlook_business(settings, outlook_cursor=None)
    person = make_person(settings)
    # The first poll only records where the inbox is.
    assert outreach.poll_replies('biz-1', settings=settings, llm=stub_llm(), now_utc=DAYTIME) == 0
    cursor = business_row(settings)['outlook_cursor']
    assert cursor and cursor.endswith('Z')
    assert not any('mailFolders' in url for _, url, _ in microsoft.calls)
    outreach.send_first_letters('biz-1', settings=settings, now_utc=DAYTIME)
    first_id = microsoft.sent[0]['Message-ID']
    microsoft.inbox.append({'id': 'AAMk-1', 'receivedDateTime': '2999-01-01T10:00:00Z',
                            'raw': raw_reply('Tell me more.', in_reply_to=first_id)})
    assert outreach.poll_replies('biz-1', settings=settings, llm=stub_llm(), now_utc=DAYTIME) == 1
    stored = messages(settings, person['id'])
    assert [row['direction'] for row in stored] == ['out', 'in', 'out']
    assert stored[1]['body'] == 'Tell me more.' and stored[1]['smtp_message_id'] == '<reply-1@clinic.example>'
    reply = microsoft.sent[1]
    assert reply['In-Reply-To'] == '<reply-1@clinic.example>'
    assert first_id in reply['References'] and '<reply-1@clinic.example>' in reply['References']
    assert business_row(settings)['outlook_cursor'] == '2999-01-01T10:00:00Z'
    # The same message is never answered twice.
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET outlook_cursor='2026-11-01T00:00:00Z'")
    assert outreach.poll_replies('biz-1', settings=settings, llm=stub_llm(), now_utc=DAYTIME) == 0
    assert len(microsoft.sent) == 2


def test_rotated_refresh_token_is_kept(settings, monkeypatch):
    enable_microsoft(settings)
    microsoft = FakeMicrosoft()
    microsoft.rotate_to = 'ms-refresh-2'
    monkeypatch.setattr(outlook, 'http_request', microsoft)
    outlook_business(settings)
    make_person(settings)
    outreach.send_first_letters('biz-1', settings=settings, now_utc=DAYTIME)
    blob = business_row(settings)['outlook_refresh_token_enc']
    assert decrypt_secret(settings, blob, outlook.REFRESH_PURPOSE) == 'ms-refresh-2'


# --- invalid_grant -> reconnect ----------------------------------------------------------

def test_invalid_grant_on_send_pauses_and_emails_owner_once(client, settings, monkeypatch):
    enable_microsoft(settings)
    microsoft = FakeMicrosoft()
    microsoft.fail_refresh = True
    monkeypatch.setattr(outlook, 'http_request', microsoft)
    mailed = []
    monkeypatch.setattr('app.notify.system_email', lambda *args: mailed.append(args) or True)
    outlook_business(settings)
    add_owner(settings)
    make_person(settings)
    assert outreach.send_first_letters('biz-1', settings=settings, now_utc=DAYTIME) == 0
    row = business_row(settings)
    assert row['outlook_status'] == 'reconnect_needed' and row['outreach_paused'] == 1
    assert mailed and mailed[0][1] == 'owner@example.com' and 'Reconnect Outlook' in mailed[0][2]
    assert guards.can_send('biz-1', 'dana@clinic.example', DAYTIME, settings=settings)[0] is False
    assert outreach.send_first_letters('biz-1', settings=settings, now_utc=DAYTIME) == 0
    assert len(mailed) == 1
    assert microsoft.sent == []


def test_invalid_grant_on_poll_pauses(settings, monkeypatch):
    enable_microsoft(settings)
    microsoft = FakeMicrosoft()
    microsoft.fail_refresh = True
    monkeypatch.setattr(outlook, 'http_request', microsoft)
    monkeypatch.setattr('app.notify.system_email', lambda *args: True)
    outlook_business(settings)
    add_owner(settings)
    assert outreach.poll_replies('biz-1', settings=settings, llm=stub_llm(), now_utc=DAYTIME) == 0
    row = business_row(settings)
    assert row['outlook_status'] == 'reconnect_needed' and row['outreach_paused'] == 1
    # While reconnect is needed, polling does nothing.
    assert outreach.poll_replies('biz-1', settings=settings, llm=stub_llm(), now_utc=DAYTIME) == 0


def test_reconnect_needed_is_shown_in_settings(client, settings):
    enable_microsoft(settings)
    signup(client)
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET outlook_address='sales@contoso.example',outlook_status='reconnect_needed'")
    page = client.get('/app/settings').text
    assert 'Reconnect needed' in page and 'sales@contoso.example' in page
    assert 'Connect Outlook / Microsoft 365</button>' in page
