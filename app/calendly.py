"""Calendly: a personal access token, verified once against the Calendly API.
No app registration needed, so the tile is always clickable. Calendly owns
free/busy and booking on its own site, so there is no slot computation here --
the agent offers the owner's scheduling link instead of a list of times.
"""
import httpx
from fastapi import HTTPException

from .db import connect
from .settings import encrypt_secret

API = 'https://api.calendly.com'
TIMEOUT = 20
TOKEN_PURPOSE = b'evorove:calendly-token:v1'


def configured(settings=None):
    return True  # no app registration needed -- a personal token is entered per business


def connected(biz):
    return bool(biz and biz.get('calendar_connected') and biz.get('calendar_provider') == 'calendly')


def connect_account(settings, business_id, token, client=None):
    token = (token or '').strip()
    if not token:
        raise HTTPException(400, 'Enter your Calendly personal access token')
    http = client or httpx.Client(timeout=TIMEOUT)
    try:
        response = http.get(API + '/users/me', headers={'Authorization': 'Bearer ' + token})
    except httpx.HTTPError as exc:
        raise HTTPException(400, 'Could not reach Calendly') from exc
    if response.status_code == 401:
        raise HTTPException(400, 'Calendly did not accept that token')
    if response.status_code >= 400:
        raise HTTPException(400, 'Could not reach Calendly')
    resource = (response.json() or {}).get('resource') or {}
    scheduling_url = resource.get('scheduling_url')
    if not scheduling_url:
        raise HTTPException(400, 'Calendly did not return a scheduling link')
    encrypted = encrypt_secret(settings, token, TOKEN_PURPOSE)
    with connect(settings.db_path) as db:
        db.execute(
            'UPDATE businesses SET calendly_token_enc=?,calendly_scheduling_url=?,'
            'calendar_provider=?,calendar_connected=1 WHERE id=?',
            (encrypted, scheduling_url, 'calendly', business_id))
        db.commit()
    return scheduling_url


def disconnect(settings, business_id):
    with connect(settings.db_path) as db:
        db.execute(
            'UPDATE businesses SET calendly_token_enc=NULL,calendly_scheduling_url=NULL,'
            'calendar_provider=NULL,calendar_connected=0 WHERE id=?', (business_id,))
        db.commit()


def offer_link(biz):
    return (biz or {}).get('calendly_scheduling_url') or None


def revoke(db, biz, settings):
    disconnect(settings, biz['id'] if biz else None)
