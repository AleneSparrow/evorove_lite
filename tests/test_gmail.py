"""Gmail OAuth mailbox: mocked Google HTTP, no network."""
import base64
import json
from email import message_from_bytes, policy
from email.message import EmailMessage
from urllib.parse import parse_qs, urlparse
from app import gmail, guards, outreach, scheduler
from app.db import connect, now
from app.settings import decrypt_password, encrypt_password
from test_core import client, form, signup, enable_ai  # noqa: F401
from test_guards import DAYTIME, make_business, make_person, settings  # noqa: F401
from test_outreach import FakeSmtp, stub_llm, messages, people, log_events


class FakeResponse:
    def __init__(self, status, payload=None, text=''):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.text = text or (json.dumps(self._payload) if payload is not None else '')
        self.content = self.text.encode() if self.text else b''

    def json(self):
        return self._payload


class FakeGoogle:
    """Enough of OAuth + Gmail API for connect, send, history, and resync."""

    def __init__(self):
        self.calls = []
        self.access = 'access-token'
        self.refresh = 'refresh-token'
        self.email = 'sales@gmail.com'
        self.history_id = '200'
        self.sent = []
        self.history = []
        self.raw_messages = {}
        self.listed = []
        self.fail_refresh = False
        self.refresh_error = {
            'error': 'invalid_grant',
            'error_description': 'Token has been expired or revoked.',
        }
        self.stale = False
        self.next_thread = 'thread-1'

    def __call__(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if url.startswith(gmail.TOKEN_URL):
            data = kwargs.get('data') or {}
            if self.fail_refresh and data.get('grant_type') == 'refresh_token':
                return FakeResponse(400, self.refresh_error)
            payload = {'access_token': self.access, 'expires_in': 3600, 'token_type': 'Bearer',
                       'scope': gmail.SCOPE_STRING}
            if data.get('grant_type') == 'authorization_code':
                payload['refresh_token'] = self.refresh
            return FakeResponse(200, payload)
        if url.startswith(gmail.REVOKE_URL):
            return FakeResponse(200, {})
        if url.endswith('/profile'):
            return FakeResponse(200, {'emailAddress': self.email, 'historyId': self.history_id})
        if url.endswith('/messages/send') and method == 'POST':
            body = kwargs.get('json') or {}
            raw = body['raw'] + '=' * (-len(body['raw']) % 4)
            parsed = message_from_bytes(base64.urlsafe_b64decode(raw), policy=policy.default)
            thread_id = body.get('threadId') or self.next_thread
            self.sent.append({'message': parsed, 'threadId': thread_id, 'raw': body['raw']})
            return FakeResponse(200, {'id': 'sent-%d' % len(self.sent), 'threadId': thread_id})
        if '/history' in url:
            if self.stale:
                return FakeResponse(404, {'error': {'code': 404, 'message': 'notFound'}})
            return FakeResponse(200, {'history': [item['record'] for item in self.history],
                                      'historyId': self.history_id})
        if url.endswith('/messages') or url.split('?')[0].endswith('/messages'):
            return FakeResponse(200, {'messages': self.listed})
        if '/messages/' in url:
            message_id = url.rstrip('/').rsplit('/', 1)[-1]
            packed = self.raw_messages[message_id]
            return FakeResponse(200, packed)
        raise AssertionError(method + ' ' + url)


def enable_google(settings):
    gmail._ACCESS.clear()
    settings.values['GOOGLE_CLIENT_ID'] = 'client.apps.googleusercontent.com'
    settings.values['GOOGLE_CLIENT_SECRET'] = 'google-secret'
    return settings


def gmail_business(settings, **over):
    fields = dict(
        smtp_host=None, smtp_user=None, smtp_password_enc=None,
        imap_host=None, imap_user=None, imap_password_enc=None,
        gmail_address='sales@gmail.com', gmail_status='connected',
        gmail_refresh_token_enc=encrypt_password(settings, 'refresh-token'),
        gmail_history_id='100', outreach_paused=0)
    fields.update(over)
    return make_business(settings, **fields)


def add_owner(settings, email='owner@example.com'):
    with connect(settings.db_path) as db:
        db.execute('INSERT INTO users(id,email,password_hash,business_id,role,created_at) VALUES (?,?,?,?,?,?)',
                   ('user-1', email, 'x', 'biz-1', 'owner', now()))


def raw_gmail(text, *, sender='dana@clinic.example', message_id='<in@clinic.example>',
              in_reply_to=None, subject='Re: A note for Dana'):
    message = EmailMessage()
    message['From'] = sender
    message['To'] = 'sales@gmail.com'
    message['Subject'] = subject
    message['Message-ID'] = message_id
    if in_reply_to:
        message['In-Reply-To'] = in_reply_to
    message.set_content(text)
    encoded = base64.urlsafe_b64encode(message.as_bytes()).decode().rstrip('=')
    return {'id': 'gm-1', 'threadId': 'thread-1', 'labelIds': ['INBOX', 'UNREAD'], 'raw': encoded}


def test_connect_gmail_redirects_with_minimum_offline_scopes(client, settings):
    enable_google(settings)
    signup(client)
    response = form(client, '/app/settings', '/app/settings/gmail/connect')
    assert response.status_code == 303
    location = response.headers['location']
    query = parse_qs(urlparse(location).query)
    assert location.startswith(gmail.AUTH_URL)
    assert query['access_type'] == ['offline']
    assert query['prompt'] == ['consent']
    scopes = query['scope'][0].split()
    assert scopes == list(gmail.SCOPES)
    assert 'gmail.modify' not in query['scope'][0] and 'mail.google.com' not in query['scope'][0]


def test_connect_callback_stores_encrypted_refresh_and_history(client, settings, monkeypatch):
    enable_google(settings)
    signup(client)
    google = FakeGoogle()
    monkeypatch.setattr(gmail, 'http_request', google)
    start = form(client, '/app/settings', '/app/settings/gmail/connect')
    state = parse_qs(urlparse(start.headers['location']).query)['state'][0]
    response = client.get('/app/settings/gmail/callback', params={'code': 'auth-code', 'state': state})
    assert response.status_code == 303
    assert 'gmail=connected' in response.headers['location']
    with connect(settings.db_path) as db:
        row = dict(db.execute('SELECT * FROM businesses').fetchone())
    assert row['gmail_address'] == 'sales@gmail.com'
    assert row['gmail_status'] == 'connected'
    assert row['gmail_history_id'] == '200'
    assert decrypt_password(settings, row['gmail_refresh_token_enc']) == 'refresh-token'
    assert 'refresh-token' not in row['gmail_refresh_token_enc']
    page = client.get('/app/settings').text
    assert 'sales@gmail.com' in page and 'Connected' in page
    assert 'Disconnect' in page
    assert row['gmail_refresh_token_enc'] not in page


def test_connect_without_google_env_fails_closed(client):
    signup(client)
    response = form(client, '/app/settings', '/app/settings/gmail/connect')
    assert response.status_code == 503


def test_gmail_send_uses_connected_address_headers_and_thread_id(settings, monkeypatch):
    enable_google(settings)
    google = FakeGoogle()
    monkeypatch.setattr(gmail, 'http_request', google)
    gmail_business(settings)
    person = make_person(settings)
    assert outreach.send_first_letters('biz-1', settings=settings, now_utc=DAYTIME) == 1
    sent = google.sent[0]
    message = sent['message']
    assert message['From'] == 'Alena <sales@gmail.com>'
    assert message['To'] == 'dana@clinic.example'
    assert message['List-Unsubscribe-Post'] == 'List-Unsubscribe=One-Click'
    assert guards.unsubscribe_url(settings, 'biz-1', person['id']) in message['List-Unsubscribe']
    assert sent['threadId'] == 'thread-1'
    stored = messages(settings, person['id'])
    assert stored[0]['gmail_thread_id'] == 'thread-1'
    assert stored[0]['smtp_message_id'] == message['Message-ID']


def test_gmail_reply_passes_thread_id_and_rfc_headers(settings, monkeypatch):
    enable_google(settings)
    google = FakeGoogle()
    monkeypatch.setattr(gmail, 'http_request', google)
    gmail_business(settings)
    person = make_person(settings)
    outreach.send_first_letters('biz-1', settings=settings, now_utc=DAYTIME)
    first_id = google.sent[0]['message']['Message-ID']
    packed = raw_gmail('Tell me more.', in_reply_to=first_id)
    google.raw_messages['gm-1'] = packed
    google.history = [{'after': '100', 'record': {
        'id': '150', 'messagesAdded': [{'message': {'id': 'gm-1', 'threadId': 'thread-1',
                                                    'labelIds': ['INBOX']}}]}}]
    assert outreach.poll_replies('biz-1', settings=settings, llm=stub_llm(), now_utc=DAYTIME) == 1
    reply = google.sent[1]
    assert reply['threadId'] == 'thread-1'
    stored = messages(settings, person['id'])
    assert [row['direction'] for row in stored] == ['out', 'in', 'out']
    assert stored[2]['in_reply_to'] == stored[1]['smtp_message_id']
    assert reply['message']['In-Reply-To'] == stored[1]['smtp_message_id']
    with connect(settings.db_path) as db:
        assert db.execute('SELECT gmail_history_id FROM businesses WHERE id=?', ('biz-1',)).fetchone()[0] == '200'


def test_gmail_history_is_incremental(settings, monkeypatch):
    enable_google(settings)
    google = FakeGoogle()
    monkeypatch.setattr(gmail, 'http_request', google)
    gmail_business(settings, gmail_history_id=None)
    make_person(settings)
    assert outreach.poll_replies('biz-1', settings=settings, llm=stub_llm(), now_utc=DAYTIME) == 0
    with connect(settings.db_path) as db:
        assert db.execute('SELECT gmail_history_id FROM businesses WHERE id=?', ('biz-1',)).fetchone()[0] == '200'
    assert messages(settings) == []
    profile_calls = [url for method, url, _ in google.calls if url.endswith('/profile')]
    history_calls = [url for method, url, _ in google.calls if '/history' in url]
    assert profile_calls and not history_calls


def test_stale_history_id_resyncs_seven_days(settings, monkeypatch):
    enable_google(settings)
    google = FakeGoogle()
    google.stale = True
    packed = raw_gmail('Tell me more.')
    google.raw_messages['gm-1'] = packed
    google.listed = [{'id': 'gm-1', 'threadId': 'thread-1'}]
    monkeypatch.setattr(gmail, 'http_request', google)
    gmail_business(settings)
    make_person(settings)
    outreach.send_first_letters('biz-1', settings=settings, send=FakeSmtp(), now_utc=DAYTIME)
    assert outreach.poll_replies('biz-1', settings=settings, llm=stub_llm(), now_utc=DAYTIME) == 1
    list_calls = [url for method, url, kw in google.calls if url.endswith('/messages')]
    assert list_calls
    assert any((kw.get('params') or {}).get('q') == 'in:inbox newer_than:7d'
               for method, url, kw in google.calls if url.endswith('/messages'))
    with connect(settings.db_path) as db:
        assert db.execute('SELECT gmail_history_id FROM businesses WHERE id=?', ('biz-1',)).fetchone()[0] == '200'


def test_revoked_token_pauses_and_emails_owner(settings, monkeypatch):
    enable_google(settings)
    google = FakeGoogle()
    google.fail_refresh = True
    monkeypatch.setattr(gmail, 'http_request', google)
    mailed = []
    monkeypatch.setattr('app.notify.system_email', lambda *args: mailed.append(args) or True)
    gmail_business(settings)
    add_owner(settings)
    make_person(settings)
    assert outreach.send_first_letters('biz-1', settings=settings, now_utc=DAYTIME) == 0
    with connect(settings.db_path) as db:
        row = db.execute('SELECT gmail_status,outreach_paused FROM businesses WHERE id=?', ('biz-1',)).fetchone()
    assert row['gmail_status'] == 'reconnect_needed'
    assert row['outreach_paused'] == 1
    assert mailed and mailed[0][1] == 'owner@example.com'
    assert 'Reconnect Gmail' in mailed[0][2]
    assert guards.can_send('biz-1', 'dana@clinic.example', DAYTIME, settings=settings)[0] is False
    # A second failure does not send another letter.
    assert outreach.send_first_letters('biz-1', settings=settings, now_utc=DAYTIME) == 0
    assert len(mailed) == 1


def test_testing_refresh_token_expiry_reconnects_without_failing_scheduler(client, settings, monkeypatch):
    """External Testing refresh tokens expire in 7 days; Google answers invalid_grant."""
    enable_google(settings)
    signup(client)
    google = FakeGoogle()
    google.fail_refresh = True
    monkeypatch.setattr(gmail, 'http_request', google)
    mailed = []
    monkeypatch.setattr('app.notify.system_email', lambda *args: mailed.append(args) or True)
    with connect(settings.db_path) as db:
        bid = db.execute('SELECT id FROM businesses').fetchone()[0]
        db.execute(
            "UPDATE businesses SET gmail_address=?,gmail_status='connected',"
            "gmail_refresh_token_enc=?,gmail_history_id=?,outreach_paused=0,"
            "smtp_host=NULL,smtp_user=NULL,smtp_password_enc=NULL",
            ('sales@gmail.com', encrypt_password(settings, 'refresh-token'), '100'))
    enable_ai(settings, bid)
    make_person(settings, business_id=bid)
    real_send, real_poll = outreach.send_first_letters, outreach.poll_replies
    monkeypatch.setattr(
        scheduler.outreach, 'send_first_letters',
        lambda business_id: real_send(business_id, settings=settings, now_utc=DAYTIME))
    monkeypatch.setattr(
        scheduler.outreach, 'poll_replies',
        lambda business_id: real_poll(business_id, settings=settings, llm=stub_llm(), now_utc=DAYTIME))
    jobs = scheduler.Scheduler(settings)
    poll_run = jobs.claim(bid, 'poll')
    jobs.execute(poll_run, bid, 'poll')
    send_run = jobs.claim(bid, 'send')
    jobs.execute(send_run, bid, 'send')
    with connect(settings.db_path) as db:
        for run_id in (poll_run, send_run):
            row = db.execute('SELECT status,error,kind FROM runs WHERE id=?', (run_id,)).fetchone()
            assert row['status'] == 'ok' and row['error'] is None, dict(row)
        biz = db.execute('SELECT gmail_status,outreach_paused FROM businesses WHERE id=?', (bid,)).fetchone()
    assert biz['gmail_status'] == 'reconnect_needed' and biz['outreach_paused'] == 1
    assert len(mailed) == 1 and mailed[0][1] == 'owner@example.com'
    assert 'Reconnect Gmail' in mailed[0][2]
    page = client.get('/app/settings').text
    assert 'Reconnect needed' in page
    assert 'Connect Gmail</button>' in page


def test_gmail_poll_revoked_token_pauses(settings, monkeypatch):
    enable_google(settings)
    google = FakeGoogle()
    google.fail_refresh = True
    monkeypatch.setattr(gmail, 'http_request', google)
    monkeypatch.setattr('app.notify.system_email', lambda *args: True)
    gmail_business(settings)
    add_owner(settings)
    make_person(settings)
    assert outreach.poll_replies('biz-1', settings=settings, llm=stub_llm(), now_utc=DAYTIME) == 0
    with connect(settings.db_path) as db:
        assert db.execute('SELECT gmail_status,outreach_paused FROM businesses WHERE id=?',
                          ('biz-1',)).fetchone()[0] == 'reconnect_needed'


def test_gmail_still_honours_cap_quiet_hours_and_suppressions(settings):
    gmail_business(settings, daily_cap=1)
    make_person(settings, email='one@clinic.example')
    make_person(settings, email='two@clinic.example')
    smtp = FakeSmtp()
    assert outreach.send_first_letters('biz-1', settings=settings, send=smtp, now_utc=DAYTIME) == 1
    assert ('send_blocked', 'daily_cap') in log_events(settings)
    guards.suppress(settings, 'biz-1', 'one@clinic.example', 'unsubscribe')
    assert guards.can_send('biz-1', 'one@clinic.example', DAYTIME, settings=settings) == (False, 'suppressed')


def test_disconnect_clears_gmail_and_shows_connect_again(client, settings, monkeypatch):
    enable_google(settings)
    signup(client)
    google = FakeGoogle()
    monkeypatch.setattr(gmail, 'http_request', google)
    start = form(client, '/app/settings', '/app/settings/gmail/connect')
    state = parse_qs(urlparse(start.headers['location']).query)['state'][0]
    client.get('/app/settings/gmail/callback', params={'code': 'auth-code', 'state': state})
    response = form(client, '/app/settings', '/app/settings/gmail/disconnect')
    assert response.status_code == 303
    with connect(settings.db_path) as db:
        row = dict(db.execute('SELECT * FROM businesses').fetchone())
    assert row['gmail_status'] is None and row['gmail_refresh_token_enc'] is None
    page = client.get('/app/settings').text
    assert 'Connect Gmail' in page and 'Disconnect' not in page


def test_duplicate_gmail_message_is_answered_once(settings, monkeypatch):
    enable_google(settings)
    google = FakeGoogle()
    monkeypatch.setattr(gmail, 'http_request', google)
    gmail_business(settings)
    person = make_person(settings)
    outreach.send_first_letters('biz-1', settings=settings, now_utc=DAYTIME)
    first_id = google.sent[0]['message']['Message-ID']
    packed = raw_gmail('Tell me more.', in_reply_to=first_id)
    google.raw_messages['gm-1'] = packed
    google.history = [{'after': '100', 'record': {
        'id': '150', 'messagesAdded': [{'message': {'id': 'gm-1', 'threadId': 'thread-1',
                                                    'labelIds': ['INBOX']}}]}}]
    llm = stub_llm()
    assert outreach.poll_replies('biz-1', settings=settings, llm=llm, now_utc=DAYTIME) == 1
    assert outreach.poll_replies('biz-1', settings=settings, llm=llm, now_utc=DAYTIME) == 0
    assert [row['direction'] for row in messages(settings, person['id'])] == ['out', 'in', 'out']
    assert people(settings)[0]['id'] == person['id']
