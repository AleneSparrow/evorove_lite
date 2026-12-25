"""Per-business provider API keys. Anthropic now; the table is ready for others."""
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .db import connect, now
from .settings import provider_cipher

PROVIDER = 'anthropic'
VALID, INVALID, CREDITS = 'valid', 'invalid', 'credits_low'
log = logging.getLogger(__name__)


class ProviderKeyError(Exception):
    """This business cannot call the model: missing, invalid, or out of credit."""


def uses_platform(settings, business_id):
    """Every business now runs on Evorove's own Anthropic key -- bring-your-own-key
    is gone from Settings (2026-12 redesign). The per-business key machinery below
    (store/verify/remove) stays, unused, in case a future plan needs it again."""
    return True


def last4(raw):
    text = (raw or '').strip()
    return text[-4:] if len(text) >= 4 else text


def encrypt_key(settings, raw):
    return provider_cipher(settings).encrypt(raw.encode()).decode()


def decrypt_key(settings, blob):
    return provider_cipher(settings).decrypt(blob.encode()).decode()


def get(settings, business_id, provider=PROVIDER):
    with connect(settings.db_path) as db:
        row = db.execute('SELECT * FROM provider_keys WHERE business_id=? AND provider=?',
                         (business_id, provider)).fetchone()
    return dict(row) if row else None


def public_view(settings, business_id, provider=PROVIDER):
    row = get(settings, business_id, provider)
    if not row:
        return None
    return {'last4': row['last4'], 'status': row['status'], 'checked_at': row['checked_at']}


def available(settings, business_id):
    """Search, send, replies, and a chat widget all read this before doing AI work."""
    if uses_platform(settings, business_id):
        return True
    row = get(settings, business_id)
    return bool(row and row['status'] == VALID)


def resolve(settings, business_id):
    """The raw key for this business only. Client-0 uses .env; nobody else ever does."""
    if not business_id:
        raise ProviderKeyError('missing')
    if uses_platform(settings, business_id):
        key = settings.get('ANTHROPIC_API_KEY')
        if not key:
            raise ProviderKeyError('missing')
        return key
    row = get(settings, business_id)
    if not row:
        raise ProviderKeyError('missing')
    if row['status'] != VALID:
        raise ProviderKeyError(row['status'])
    return decrypt_key(settings, row['key_encrypted'])


def store(settings, business_id, raw, *, status=VALID, provider=PROVIDER):
    """Write an already-checked key. Tests use this to skip the network."""
    blob, tail, stamp = encrypt_key(settings, raw.strip()), last4(raw), now()
    with connect(settings.db_path) as db:
        db.execute(
            'INSERT INTO provider_keys(business_id,provider,key_encrypted,last4,status,checked_at,created_at) '
            'VALUES (?,?,?,?,?,?,?) ON CONFLICT(business_id,provider) DO UPDATE SET '
            'key_encrypted=excluded.key_encrypted,last4=excluded.last4,status=excluded.status,'
            'checked_at=excluded.checked_at',
            (business_id, provider, blob, tail, status, stamp, stamp))
    return public_view(settings, business_id, provider)


def remove(settings, business_id, provider=PROVIDER):
    with connect(settings.db_path) as db:
        db.execute('DELETE FROM provider_keys WHERE business_id=? AND provider=?', (business_id, provider))


def credits_error(exc):
    if getattr(exc, 'status_code', None) == 402:
        return True
    body = getattr(exc, 'body', None)
    if isinstance(body, dict):
        body = json.dumps(body)
    text = ' '.join(part for part in (body, str(exc)) if part).lower()
    return 'credit balance too low' in text or 'credit balance is too low' in text


def verify_anthropic(api_key):
    """Light auth check: list models, no completion. Returns a status string."""
    import anthropic
    try:
        anthropic.Anthropic(api_key=api_key, max_retries=0, timeout=20).models.list()
        return VALID
    except anthropic.APIStatusError as exc:
        return CREDITS if credits_error(exc) else INVALID


def save(settings, business_id, raw):
    key = (raw or '').strip()
    if len(key) < 8:
        raise ValueError('Enter an Anthropic API key')
    try:
        status = verify_anthropic(key)
    except Exception as exc:
        from fastapi import HTTPException
        log.warning('anthropic key check failed type=%s', type(exc).__name__)
        raise HTTPException(503, 'Could not reach Anthropic. Try again in a minute.') from None
    return store(settings, business_id, key, status=status)


def blame(exc):
    code = getattr(exc, 'status_code', None)
    return code in {401, 403, 402} or credits_error(exc)


def reason_for(exc):
    return CREDITS if credits_error(exc) else INVALID


def handle_api_error(settings, business_id, exc):
    """Pause this business, email the owner once, never take down the scheduler."""
    status = reason_for(exc)
    if not uses_platform(settings, business_id):
        row = get(settings, business_id)
        if row and row['status'] != status:
            with connect(settings.db_path) as db:
                db.execute('UPDATE provider_keys SET status=?,checked_at=? WHERE business_id=? AND provider=?',
                           (status, now(), business_id, PROVIDER))
    _notify_owner(settings, business_id, status)
    return True


def _notify_owner(settings, business_id, status):
    """Every business now runs on the shared platform key (uses_platform is
    unconditionally True -- BYOK is gone from Settings), so a platform-key
    failure is Evorove's own outage, not something this business's owner can
    fix: there is no key field left in Settings to point them at. Alert the
    operator (client zero's own owner) instead of emailing every affected
    customer a dead-end "add it in Settings" instruction they cannot act on.
    The legacy per-business key path (kept for a possible future plan) still
    emails that business's own owner, since it is their own key to replace."""
    from . import notify
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with connect(settings.db_path) as db:
        if db.execute("SELECT 1 FROM log WHERE business_id=? AND event='ai_key_mail' AND created_at>=?",
                      (business_id, since)).fetchone():
            return
        db.execute("INSERT INTO log(business_id,event,detail,created_at) VALUES (?,'ai_key_mail',?,?)",
                   (business_id, status, now()))
    if uses_platform(settings, business_id):
        operator_id = settings.get('CLIENT_ZERO_BUSINESS_ID')
        if not operator_id or operator_id == business_id:
            return  # client zero's own business hit this: already logged above
        subject = 'Evorove AI is down for customers (platform Anthropic key)'
        body = ('The shared Anthropic key is rejected (%s) for business %s and likely for others too.\n'
                'Customers are getting the safe fallback reply instead of a real one.\n'
                'Check Plans & Billing on the Anthropic account and the key in the server .env.\n'
                % (status, business_id))
        try:
            notify.owner_email(settings, operator_id, subject, body)
        except Exception:
            log.warning('operator alert email failed business=%s', business_id)
        return
    subject = 'Your Anthropic API key needs attention'
    body = ('Evorove paused AI for your business because the Anthropic API key is not usable.\n'
            'Add or replace it in Settings to start again:\n'
            f'{settings.base_url}/app/settings\n')
    try:
        notify.owner_email(settings, business_id, subject, body)
    except Exception:
        log.warning('owner email failed business=%s', business_id)


def _price_spec(settings):
    path = Path(settings.get('MODEL_PRICES_PATH') or Path(__file__).with_name('model_prices.json'))
    data = json.loads(path.read_text())
    model = settings.get('ANTHROPIC_MODEL')
    models = data.get('models') or {}
    if model in models:
        return models[model]
    for name, spec in models.items():
        if model.startswith(name):
            return spec
    return data['default']


def estimate_usd(settings, tokens_in, tokens_out):
    spec = _price_spec(settings)
    return (tokens_in / 1_000_000) * float(spec['input_per_million']) + (
        tokens_out / 1_000_000) * float(spec['output_per_million'])


def month_usage(settings, business_id, current=None):
    current = current or datetime.now(timezone.utc)
    start = current.astimezone(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    with connect(settings.db_path) as db:
        row = db.execute(
            'SELECT COALESCE(SUM(tokens_in),0), COALESCE(SUM(tokens_out),0) FROM runs '
            'WHERE business_id=? AND started_at>=?', (business_id, start.isoformat())).fetchone()
    incoming, outgoing = int(row[0]), int(row[1])
    usd = estimate_usd(settings, incoming, outgoing)
    return {'tokens': incoming + outgoing, 'tokens_in': incoming, 'tokens_out': outgoing,
            'usd': usd, 'usd_text': f'{usd:.2f}'}
