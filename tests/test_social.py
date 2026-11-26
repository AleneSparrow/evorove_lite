"""Google and Microsoft sign-in, with the providers replaced by a local signer."""
import base64
import hashlib
import json
import logging
import time
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import HTTPException

from app import auth, social
from app.db import connect, migrate
from test_core import client, form, settings

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def test_new_social_login_creates_owner_and_business(settings):
    migrate(settings.db_path)
    user_id = auth.complete_social_login(settings, 'google', 'sub-new', 'NEW@example.com', 'Northwind Studio')
    with connect(settings.db_path) as db:
        user = db.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
        business = db.execute('SELECT * FROM businesses WHERE id=?', (user['business_id'],)).fetchone()
        identity = db.execute('SELECT * FROM auth_identities').fetchone()
    assert user['email'] == 'new@example.com'
    assert user['role'] == 'owner'
    assert user['password_hash'] == auth.OAUTH_ONLY_PASSWORD
    assert not auth.has_password(user)
    assert business['name'] == 'Northwind Studio'
    assert identity['provider'] == 'google'
    assert identity['subject'] == 'sub-new'
    assert identity['email'] == 'new@example.com'
    with pytest.raises(HTTPException) as error:
        auth.login(settings, 'new@example.com', 'long password 123', '127.0.0.1')
    assert error.value.status_code == 401


def test_existing_email_links_provider_and_signs_into_that_account(settings):
    migrate(settings.db_path)
    existing = auth.signup(settings, 'owner@example.com', 'long password 123', 'Acme')
    linked = auth.complete_social_login(settings, 'microsoft', 'ms-subject', 'OWNER@example.com', 'Ignored Name')
    assert linked == existing
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM users').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM businesses').fetchone()[0] == 1
        row = db.execute('SELECT * FROM auth_identities').fetchone()
    assert row['user_id'] == existing
    assert row['provider'] == 'microsoft'
    assert row['email'] == 'owner@example.com'
    assert auth.login(settings, 'owner@example.com', 'long password 123', '127.0.0.1') == existing


def test_same_subject_returns_the_original_account(settings):
    migrate(settings.db_path)
    first = auth.complete_social_login(settings, 'google', 'sub-stable', 'first@example.com', 'First')
    again = auth.complete_social_login(settings, 'google', 'sub-stable', 'first@example.com', 'Renamed')
    assert again == first
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM auth_identities').fetchone()[0] == 1
        assert db.execute('SELECT name FROM businesses').fetchone()[0] == 'First'


def test_second_subject_for_the_same_provider_is_refused(settings):
    migrate(settings.db_path)
    auth.signup(settings, 'owner@example.com', 'long password 123', 'Acme')
    auth.complete_social_login(settings, 'google', 'sub-a', 'owner@example.com', 'Acme')
    with pytest.raises(HTTPException) as error:
        auth.complete_social_login(settings, 'google', 'sub-b', 'owner@example.com', 'Acme')
    assert error.value.status_code == 409
    with connect(settings.db_path) as db:
        assert db.execute('SELECT subject FROM auth_identities').fetchone()[0] == 'sub-a'


def test_unlink_last_sign_in_method_is_forbidden(settings):
    migrate(settings.db_path)
    user_id = auth.complete_social_login(settings, 'google', 'only-sub', 'only@example.com', 'Only')
    with pytest.raises(HTTPException) as error:
        auth.unlink_identity(settings, user_id, 'google')
    assert error.value.status_code == 403
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM auth_identities').fetchone()[0] == 1
    methods = auth.sign_in_methods(settings, user_id)
    assert [item['provider'] for item in methods] == ['google']
    assert methods[0]['removable'] is False


def test_unlink_is_allowed_when_another_method_remains(settings):
    migrate(settings.db_path)
    user_id = auth.signup(settings, 'owner@example.com', 'long password 123', 'Acme')
    auth.complete_social_login(settings, 'google', 'sub-a', 'owner@example.com', 'Acme')
    auth.complete_social_login(settings, 'microsoft', 'ms-a', 'owner@example.com', 'Acme')
    auth.unlink_identity(settings, user_id, 'google')
    with connect(settings.db_path) as db:
        left = {row['provider'] for row in db.execute('SELECT provider FROM auth_identities')}
    assert left == {'microsoft'}
    assert auth.login(settings, 'owner@example.com', 'long password 123', '127.0.0.1') == user_id
    auth.unlink_identity(settings, user_id, 'microsoft')
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM auth_identities').fetchone()[0] == 0
    with pytest.raises(HTTPException) as error:
        auth.unlink_identity(settings, user_id, 'microsoft')
    assert error.value.status_code == 404


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def public_jwk(key, kid='test-key'):
    numbers = key.public_key().public_numbers()

    def enc(number):
        return b64url(number.to_bytes((number.bit_length() + 7) // 8, 'big'))

    return {'kty': 'RSA', 'alg': 'RS256', 'use': 'sig', 'kid': kid, 'n': enc(numbers.n), 'e': enc(numbers.e)}


def jwt_token(key, claims, *, kid='test-key', alg='RS256'):
    header = {'alg': alg, 'typ': 'JWT', 'kid': kid}
    signing = b64url(json.dumps(header, separators=(',', ':')).encode()) + '.' + b64url(json.dumps(claims, separators=(',', ':')).encode())
    if alg == 'none':
        return signing + '.'
    signature = key.sign(signing.encode(), padding.PKCS1v15(), hashes.SHA256())
    return signing + '.' + b64url(signature)


class JsonResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def enable(settings, *providers):
    if 'google' in providers:
        settings.values['GOOGLE_CLIENT_ID'] = 'google-client'
        settings.values['GOOGLE_CLIENT_SECRET'] = 'google-secret'
    if 'microsoft' in providers:
        settings.values['MS_CLIENT_ID'] = 'ms-client'
        settings.values['MS_CLIENT_SECRET'] = 'ms-secret'


def provider_claims(provider, **extra):
    if provider == 'google':
        claims = {
            'iss': 'https://accounts.google.com', 'aud': 'google-client', 'sub': 'google-subject',
            'email': 'new@example.com', 'email_verified': True, 'name': 'New Owner',
        }
    else:
        tid = extra.pop('tid', social.MSA_TENANT)
        claims = {
            'iss': f'https://login.microsoftonline.com/{tid}/v2.0', 'aud': 'ms-client', 'tid': tid, 'ver': '2.0',
            'sub': 'ms-subject', 'email': 'person@outlook.com', 'name': 'Personal Owner',
        }
    claims.update(extra)
    return claims


def callback(client, monkeypatch, provider, claims, *, state=None, code='auth-code', signing_key=KEY, jwk_key=KEY):
    social._JWKS.clear()
    start = client.get(f'/auth/{provider}/start?from=login')
    assert start.status_code == 303, start.text
    params = parse_qs(urlparse(start.headers['location']).query)
    claims = dict(claims)
    claims.setdefault('nonce', params['nonce'][0])
    now = int(time.time())
    claims.setdefault('iat', now)
    claims.setdefault('exp', now + 600)
    seen = []

    def http_request(method, url, **kwargs):
        seen.append((method, url, kwargs.get('data')))
        if method == 'POST':
            return JsonResponse(200, {'id_token': jwt_token(signing_key, claims), 'access_token': 'should-not-leak'})
        return JsonResponse(200, {'keys': [public_jwk(jwk_key)]})

    monkeypatch.setattr(social, 'http_request', http_request)
    sent_state = params['state'][0] if state is None else state
    response = client.get(f'/auth/{provider}/callback', params={'code': code, 'state': sent_state})
    return response, params, seen, start


def test_buttons_follow_configured_providers(client, settings):
    login = client.get('/login').text
    signup = client.get('/signup').text
    assert 'Continue with Google' not in login and 'Continue with Microsoft' not in login
    assert 'Continue with Google' not in signup and 'Continue with Microsoft' not in signup
    assert client.get('/auth/google/start').status_code == 404
    enable(settings, 'google')
    login = client.get('/login').text
    assert 'Continue with Google' in login and 'Continue with Microsoft' not in login
    assert 'href="/auth/google/start?from=login"' in login
    assert 'href="/auth/google/start?from=signup"' in client.get('/signup').text
    enable(settings, 'microsoft')
    assert 'Continue with Microsoft' in client.get('/login').text


def test_authorize_url_uses_base_url_and_pkce(client, settings):
    enable(settings, 'google')
    start = client.get('/auth/google/start')
    assert start.status_code == 303
    location = start.headers['location']
    assert location.startswith('https://accounts.google.com/o/oauth2/v2/auth?')
    params = parse_qs(urlparse(location).query)
    assert params['redirect_uri'] == ['https://testserver/auth/google/callback']
    assert params['scope'] == ['openid email profile']
    assert params['response_type'] == ['code']
    assert params['code_challenge_method'] == ['S256']
    assert len(params['code_challenge'][0]) >= 43
    assert 'google-secret' not in location
    cookie = start.headers['set-cookie']
    assert 'HttpOnly' in cookie and 'Secure' in cookie and 'SameSite=lax' in cookie


def test_google_creates_a_new_account(client, settings, monkeypatch):
    enable(settings, 'google')
    response, params, seen, _start = callback(client, monkeypatch, 'google', provider_claims('google'))
    assert response.status_code == 303 and response.headers['location'] == '/app'
    assert 'should-not-leak' not in response.text
    assert client.get('/app').status_code == 200
    with connect(settings.db_path) as db:
        user = db.execute('SELECT * FROM users').fetchone()
        business = db.execute('SELECT name FROM businesses').fetchone()
        identity = db.execute('SELECT * FROM auth_identities').fetchone()
        stored = ' '.join(str(tuple(row)) for row in db.execute('SELECT event, detail FROM log'))
    assert user['email'] == 'new@example.com'
    assert user['password_hash'] == auth.OAUTH_ONLY_PASSWORD
    assert business['name'] == 'New Owner'
    assert identity['provider'] == 'google' and identity['subject'] == 'google-subject'
    assert 'should-not-leak' not in stored and 'google-secret' not in stored
    verifier = next(data['code_verifier'] for _method, url, data in seen if data)
    assert b64url(hashlib.sha256(verifier.encode()).digest()) == params['code_challenge'][0]


def test_google_links_an_existing_email(client, settings, monkeypatch):
    enable(settings, 'google')
    assert form(client, '/signup', email='owner@example.com', password='long password 123', business_name='Acme').status_code == 303
    assert form(client, '/app', '/logout').status_code == 303
    response, _params, _seen, _start = callback(
        client, monkeypatch, 'google', provider_claims('google', email='owner@example.com', name='Someone Else'))
    assert response.status_code == 303 and response.headers['location'] == '/app'
    page = client.get('/app').text
    assert 'Acme' in page
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM users').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM businesses').fetchone()[0] == 1
        identity = db.execute('SELECT * FROM auth_identities').fetchone()
    assert identity['email'] == 'owner@example.com'
    assert identity['provider'] == 'google'


def test_unverified_email_is_refused(client, settings, monkeypatch):
    enable(settings, 'google')
    response, _params, _seen, _start = callback(
        client, monkeypatch, 'google', provider_claims('google', email_verified=False))
    assert response.status_code == 303
    assert response.headers['location'] == '/login?error=unverified'
    assert 'should-not-leak' not in response.text
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM users').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM auth_identities').fetchone()[0] == 0
    assert 'not confirmed' in client.get('/login?error=unverified').text


def test_wrong_state_is_refused_without_calling_the_provider(client, settings, monkeypatch):
    enable(settings, 'google')
    social._JWKS.clear()
    start = client.get('/auth/google/start')
    assert start.status_code == 303

    def explode(*_args, **_kwargs):
        raise AssertionError('provider was contacted')

    monkeypatch.setattr(social, 'http_request', explode)
    response = client.get('/auth/google/callback', params={'code': 'auth-code', 'state': 'not-the-state'})
    assert response.status_code == 303
    assert response.headers['location'] == '/login?error=state'
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM users').fetchone()[0] == 0
    assert 'expired' in client.get(response.headers['location']).text
    assert 'google-secret' not in client.get('/login?error=state').text


def test_bad_signature_and_audience_are_refused(client, settings, monkeypatch):
    enable(settings, 'google')
    response, _params, _seen, _start = callback(
        client, monkeypatch, 'google', provider_claims('google'), signing_key=OTHER_KEY, jwk_key=KEY)
    assert response.headers['location'] == '/login?error=failed'
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM users').fetchone()[0] == 0
    response, _params, _seen, _start = callback(
        client, monkeypatch, 'google', provider_claims('google', aud='someone-else'))
    assert response.headers['location'] == '/login?error=failed'


def test_microsoft_personal_account_signs_in_and_work_email_without_proof_does_not(client, settings, monkeypatch, caplog):
    enable(settings, 'microsoft')
    caplog.set_level(logging.DEBUG)
    response, params, _seen, start = callback(client, monkeypatch, 'microsoft', provider_claims('microsoft'))
    assert start.headers['location'].startswith('https://login.microsoftonline.com/common/oauth2/v2.0/authorize?')
    assert params['redirect_uri'] == ['https://testserver/auth/microsoft/callback']
    assert params['scope'] == ['openid email profile']
    assert response.status_code == 303 and response.headers['location'] == '/app'
    assert 'should-not-leak' not in caplog.text
    with connect(settings.db_path) as db:
        assert db.execute('SELECT email FROM users').fetchone()[0] == 'person@outlook.com'
    assert form(client, '/app', '/logout').status_code == 303

    work = provider_claims('microsoft', tid='11111111-2222-3333-4444-555555555555', email='worker@contoso.com', sub='work-subject')
    refused, _params, _seen, _start = callback(client, monkeypatch, 'microsoft', work)
    assert refused.headers['location'] == '/login?error=unverified'
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM users').fetchone()[0] == 1

    proved = dict(work, xms_edov=True, sub='work-proved')
    accepted, _params, _seen, _start = callback(client, monkeypatch, 'microsoft', proved)
    assert accepted.headers['location'] == '/app'
    with connect(settings.db_path) as db:
        emails = {row[0] for row in db.execute('SELECT email FROM users')}
    assert 'worker@contoso.com' in emails


def test_explicit_unverified_microsoft_email_is_refused(client, settings, monkeypatch):
    enable(settings, 'microsoft')
    claims = provider_claims('microsoft', email_verified=False)
    response, _params, _seen, _start = callback(client, monkeypatch, 'microsoft', claims)
    assert response.headers['location'] == '/login?error=unverified'
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM users').fetchone()[0] == 0


def test_unlink_last_method_is_forbidden_over_http(client, settings, monkeypatch):
    enable(settings, 'google')
    assert callback(client, monkeypatch, 'google', provider_claims('google'))[0].headers['location'] == '/app'
    page = client.get('/app/settings').text
    assert 'Only way in' in page and 'Unlink' not in page
    refused = form(client, '/app/settings', '/app/settings/sign-in/google/unlink')
    assert refused.status_code == 403
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM auth_identities').fetchone()[0] == 1


def test_unlink_google_keeps_password_login(client, settings, monkeypatch):
    enable(settings, 'google')
    assert form(client, '/signup', email='owner@example.com', password='long password 123', business_name='Acme').status_code == 303
    assert form(client, '/app', '/logout').status_code == 303
    assert callback(client, monkeypatch, 'google', provider_claims('google', email='owner@example.com'))[0].headers['location'] == '/app'
    removed = form(client, '/app/settings', '/app/settings/sign-in/google/unlink')
    assert removed.status_code == 303 and removed.headers['location'] == '/app/settings?signin=removed'
    page = client.get(removed.headers['location']).text
    account = page.split('id="account"', 1)[1]
    assert 'Sign-in method removed.' in page
    assert 'Email and password' in account
    assert 'Unlink' not in account
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM auth_identities').fetchone()[0] == 0
    assert form(client, '/app', '/logout').status_code == 303
    assert form(client, '/login', email='owner@example.com', password='long password 123').status_code == 303
