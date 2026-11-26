"""Sign in with Google or Microsoft. One button each.

The browser is sent to the provider with a signed state cookie and PKCE.
The callback checks that state, exchanges the code, and accepts the id_token
only after its signature, audience, issuer, expiry and nonce check out.
Nothing from the token response is written to the log or the database except
the verified email and the provider's subject.

Google puts email_verified on the id_token. Microsoft does not. Their
documentation (ID token claims, optional claims) says the email claim is not
guaranteed and must not be trusted on its own. A work or school address counts
only when Microsoft sends xms_edov true (the domain owner verified it) or
verified_primary_email. A personal Microsoft account is the consumer tenant
9188040d-6c67-4c5b-b112-36a304b66dad; Microsoft verifies that email itself.
An explicit email_verified false, or xms_edov false, is always a refusal.
"""
import base64
import hashlib
import json
import re
import secrets
import time
from urllib.parse import urlencode

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import HTTPException
from itsdangerous import BadSignature, URLSafeTimedSerializer

from . import auth

COOKIE = 'evorove_oauth'
SKEW = 60
MSA_TENANT = '9188040d-6c67-4c5b-b112-36a304b66dad'
TENANT = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
ISSUER = re.compile(r'https://login\.microsoftonline\.com/([0-9a-fA-F-]{36})/v2\.0')
ERROR_TEXT = {
    'state': 'That sign-in link expired. Try the button again.',
    'unverified': 'That email address is not confirmed by the provider.',
    'denied': 'Sign-in was cancelled.',
    'failed': 'Sign-in did not complete. Try again.',
    'conflict': 'This email is already linked to a different account at that provider.',
}
PROVIDERS = {
    'google': {
        'label': 'Continue with Google',
        'auth': 'https://accounts.google.com/o/oauth2/v2/auth',
        'token': 'https://oauth2.googleapis.com/token',
        'jwks': 'https://www.googleapis.com/oauth2/v3/certs',
        'client_id': 'GOOGLE_CLIENT_ID',
        'client_secret': 'GOOGLE_CLIENT_SECRET',
    },
    'microsoft': {
        'label': 'Continue with Microsoft',
        'auth': 'https://login.microsoftonline.com/common/oauth2/v2.0/authorize',
        'token': 'https://login.microsoftonline.com/common/oauth2/v2.0/token',
        'jwks': 'https://login.microsoftonline.com/common/discovery/v2.0/keys',
        'client_id': 'MS_CLIENT_ID',
        'client_secret': 'MS_CLIENT_SECRET',
    },
}
SCOPES = 'openid email profile'
_JWKS = {}


class SocialLoginError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def configured(settings):
    return [{'id': name, 'label': spec['label']} for name, spec in PROVIDERS.items() if _credentials(settings, name)]


def redirect_uri(settings, provider):
    return settings.base_url + '/auth/' + provider + '/callback'


def begin(settings, provider, return_to):
    if provider not in PROVIDERS or not _credentials(settings, provider):
        raise HTTPException(404, 'That sign-in method is not available')
    if return_to not in {'login', 'signup'}:
        return_to = 'login'
    client_id, _secret = _credentials(settings, provider)
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    params = {
        'client_id': client_id,
        'redirect_uri': redirect_uri(settings, provider),
        'response_type': 'code',
        'scope': SCOPES,
        'state': state,
        'nonce': nonce,
        'code_challenge': _pkce(verifier),
        'code_challenge_method': 'S256',
        'prompt': 'select_account',
    }
    if provider == 'microsoft':
        params['response_mode'] = 'query'
    signed = _serializer(settings).dumps({'p': provider, 's': state, 'n': nonce, 'v': verifier, 'r': return_to})
    return PROVIDERS[provider]['auth'] + '?' + urlencode(params), signed


def return_page(settings, cookie):
    try:
        payload = _serializer(settings).loads(cookie or '', max_age=600)
    except BadSignature:
        return 'login'
    page = payload.get('r') if isinstance(payload, dict) else None
    return page if page in {'login', 'signup'} else 'login'


def finish(settings, provider, code, state, cookie):
    if provider not in PROVIDERS or not _credentials(settings, provider):
        raise SocialLoginError('failed')
    try:
        payload = _serializer(settings).loads(cookie or '', max_age=600)
    except BadSignature:
        raise SocialLoginError('state') from None
    if not isinstance(payload, dict) or payload.get('p') != provider or not _same(payload.get('s'), state):
        raise SocialLoginError('state')
    verifier, nonce = payload.get('v'), payload.get('n')
    if not isinstance(verifier, str) or not isinstance(nonce, str) or not isinstance(code, str) or not code or len(code) > 2048:
        raise SocialLoginError('failed')
    token = _exchange(settings, provider, code, verifier)
    claims = _verified_claims(settings, provider, token, nonce)
    email = _verified_email(provider, claims)
    if not email:
        raise SocialLoginError('unverified')
    subject = claims.get('sub')
    if not isinstance(subject, str):
        raise SocialLoginError('failed')
    name = claims.get('name') if isinstance(claims.get('name'), str) else ''
    try:
        return auth.complete_social_login(settings, provider, subject, email, name)
    except HTTPException as exc:
        raise SocialLoginError('conflict' if exc.status_code == 409 else 'failed') from None


def http_request(method, url, **kwargs):
    timeout = kwargs.pop('timeout', 20)
    with httpx.Client(timeout=timeout) as client:
        return client.request(method, url, follow_redirects=False, **kwargs)


def _credentials(settings, provider):
    spec = PROVIDERS[provider]
    client_id = settings.get(spec['client_id']).strip()
    secret = settings.get(spec['client_secret']).strip()
    if not client_id or not secret:
        return None
    return client_id, secret


def _serializer(settings):
    return URLSafeTimedSerializer(settings.secret, salt='social-login')


def _pkce(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()


def _same(left, right):
    if not isinstance(left, str) or not isinstance(right, str) or len(left) != len(right) or not left:
        return False
    return secrets.compare_digest(left, right)


def _exchange(settings, provider, code, verifier):
    """Exchange the code. The body also carries an access token; it is not kept."""
    client_id, secret = _credentials(settings, provider)
    try:
        response = http_request('POST', PROVIDERS[provider]['token'], data={
            'grant_type': 'authorization_code',
            'code': code,
            'redirect_uri': redirect_uri(settings, provider),
            'client_id': client_id,
            'client_secret': secret,
            'code_verifier': verifier,
        }, headers={'Accept': 'application/json'})
    except Exception:
        raise SocialLoginError('failed') from None
    if response.status_code != 200:
        raise SocialLoginError('failed')
    try:
        body = response.json()
    except Exception:
        raise SocialLoginError('failed') from None
    token = body.get('id_token') if isinstance(body, dict) else None
    if not isinstance(token, str):
        raise SocialLoginError('failed')
    return token


def _verified_claims(settings, provider, token, nonce):
    if not isinstance(token, str) or token.count('.') != 2 or len(token) > 16000:
        raise SocialLoginError('failed')
    header_b64, payload_b64, signature_b64 = token.split('.')
    try:
        header = json.loads(_b64decode(header_b64))
    except (ValueError, json.JSONDecodeError):
        raise SocialLoginError('failed') from None
    if not isinstance(header, dict) or header.get('alg') != 'RS256' or header.get('crit'):
        raise SocialLoginError('failed')
    kid = header.get('kid')
    if not isinstance(kid, str) or not kid or len(kid) > 128:
        raise SocialLoginError('failed')
    try:
        public_key = _rsa(_jwk(PROVIDERS[provider]['jwks'], kid))
        public_key.verify(_b64decode(signature_b64), (header_b64 + '.' + payload_b64).encode(), padding.PKCS1v15(), hashes.SHA256())
        claims = json.loads(_b64decode(payload_b64))
    except (ValueError, json.JSONDecodeError, InvalidSignature, TypeError):
        raise SocialLoginError('failed') from None
    if not isinstance(claims, dict):
        raise SocialLoginError('failed')
    _check_time(claims)
    _check_audience(claims, _credentials(settings, provider)[0], ignore_case=(provider == 'microsoft'))
    _check_issuer(provider, claims)
    if not _same(str(claims.get('nonce') or ''), nonce):
        raise SocialLoginError('failed')
    return claims


def _check_time(claims):
    now = int(time.time())
    exp, iat = claims.get('exp'), claims.get('iat')
    if _bad_stamp(exp) or _bad_stamp(iat) or exp < now - SKEW or iat > now + SKEW:
        raise SocialLoginError('failed')
    nbf = claims.get('nbf')
    if nbf is not None and (_bad_stamp(nbf) or nbf > now + SKEW):
        raise SocialLoginError('failed')


def _bad_stamp(value):
    return isinstance(value, bool) or not isinstance(value, int)


def _check_audience(claims, client_id, *, ignore_case):
    aud = claims.get('aud')
    if isinstance(aud, str):
        audiences = [aud]
    elif isinstance(aud, list) and aud and all(isinstance(item, str) for item in aud):
        audiences = aud
    else:
        raise SocialLoginError('failed')

    def norm(value):
        return value.lower() if ignore_case else value

    if not client_id or norm(client_id) not in {norm(item) for item in audiences}:
        raise SocialLoginError('failed')
    azp = claims.get('azp')
    if azp is None:
        if len(audiences) > 1:
            raise SocialLoginError('failed')
        return
    if not isinstance(azp, str) or norm(azp) != norm(client_id):
        raise SocialLoginError('failed')


def _check_issuer(provider, claims):
    iss = claims.get('iss')
    if provider == 'google':
        if iss not in {'https://accounts.google.com', 'accounts.google.com'}:
            raise SocialLoginError('failed')
        return
    tid = claims.get('tid')
    match = ISSUER.fullmatch(iss) if isinstance(iss, str) else None
    if not isinstance(tid, str) or not TENANT.fullmatch(tid.lower()) or not match or match.group(1).lower() != tid.lower():
        raise SocialLoginError('failed')
    if claims.get('ver') not in (None, '2.0'):
        raise SocialLoginError('failed')


def _verified_email(provider, claims):
    if provider == 'google':
        if not _verified_flag(claims.get('email_verified')):
            return None
        email = claims.get('email')
        return email if isinstance(email, str) else None
    return _microsoft_email(claims)


def _verified_flag(value):
    return value is True or value == 'true'


def _microsoft_email(claims):
    """Return the address Microsoft has actually confirmed, or None.

    email on its own is an editable directory field (see the ID token reference).
    xms_edov is the documented domain-owner check and is only meaningful together
    with email. verified_primary_email comes from PrimaryAuthoritativeEmail.
    Personal accounts live in the consumer tenant and are verified by Microsoft.
    """
    if claims.get('email_verified') is False or claims.get('email_verified') == 'false' or claims.get('xms_edov') is False:
        return None
    email = claims.get('email').strip() if isinstance(claims.get('email'), str) else ''
    if _verified_flag(claims.get('email_verified')):
        return email or None
    primary = claims.get('verified_primary_email')
    if isinstance(primary, str) and primary.strip():
        return primary.strip()
    if claims.get('xms_edov') is True and email:
        return email
    if _personal_account(claims) and email:
        return email
    return None


def _personal_account(claims):
    tid = str(claims.get('tid') or '').lower()
    iss = str(claims.get('iss') or '').lower()
    if tid != MSA_TENANT or MSA_TENANT not in iss:
        return False
    idp = claims.get('idp')
    if idp is None or idp == '':
        return True
    if not isinstance(idp, str):
        return False
    lowered = idp.lower()
    return lowered in {'live.com', 'https://login.live.com'} or MSA_TENANT in lowered


def _jwk(url, kid):
    cached = _JWKS.get(url)
    keys = cached[1] if cached and time.time() - cached[0] < 3600 else None
    if not keys or kid not in keys:
        keys = _load_jwks(url)
    if kid not in keys:
        raise SocialLoginError('failed')
    return keys[kid]


def _load_jwks(url):
    try:
        response = http_request('GET', url, headers={'Accept': 'application/json'})
    except Exception:
        raise SocialLoginError('failed') from None
    if response.status_code != 200:
        raise SocialLoginError('failed')
    try:
        body = response.json()
    except Exception:
        raise SocialLoginError('failed') from None
    keys = {}
    for item in (body.get('keys') if isinstance(body, dict) else None) or []:
        if isinstance(item, dict) and isinstance(item.get('kid'), str):
            keys[item['kid']] = item
    if not keys:
        raise SocialLoginError('failed')
    _JWKS[url] = (time.time(), keys)
    return keys


def _rsa(jwk):
    if not isinstance(jwk, dict) or jwk.get('kty') != 'RSA' or jwk.get('alg') not in (None, 'RS256') or jwk.get('use') not in (None, 'sig'):
        raise ValueError('jwk')
    modulus = int.from_bytes(_b64decode(jwk['n']), 'big')
    exponent = int.from_bytes(_b64decode(jwk['e']), 'big')
    if exponent < 3 or modulus.bit_length() < 2047:
        raise ValueError('jwk')
    return rsa.RSAPublicNumbers(exponent, modulus).public_key()


def _b64decode(value):
    if not isinstance(value, str) or not value or len(value) > 20000:
        raise ValueError('b64')
    return base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))
