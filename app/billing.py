"""Manual PayPal subscriptions: trial at signup, owner activation, paid_until."""
from datetime import datetime, timedelta, timezone
from math import ceil
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from fastapi import HTTPException

from .db import connect, now

TRIAL_DAYS = 7
PAID_DAYS = 30
REMINDER_DAYS = 3
DEFAULT_TRIAL_SENDS = 30
DEFAULT_TRIAL_SEARCH_RUNS = 1
PAYMENT_HELP = (
    'Secure card payment via PayPal. No PayPal account needed. '
    'Your plan is activated within a few hours after payment.'
)
PAID_PLANS = {'starter', 'pro'}
STATUSES = {"on_trial", "active", "paused", "past_due", "unpaid", "cancelled", "expired"}


def utc_date(value):
    """Accept only timezone-aware timestamps; invalid values fail closed."""
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def field(row, name, default=None):
    """Read a column from a mapping or sqlite3.Row."""
    if row is None:
        return default
    try:
        if name not in row.keys():
            return default
        return row[name]
    except AttributeError:
        return row.get(name, default) if isinstance(row, dict) else default


def is_client_zero(business, settings):
    """Evorove selling its own subscription. Pass `settings` (not a bare id) so every
    caller that already has it gets the carve-out for free -- there is no separate
    value to remember to thread through."""
    client_zero_id = settings.get('CLIENT_ZERO_BUSINESS_ID') if settings is not None else ''
    return bool(client_zero_id) and business['id'] == client_zero_id


def env_int(settings, name, default):
    raw = settings.get(name) if settings is not None else None
    try:
        value = int(default if raw in (None, '') else raw)
        return value if value >= 0 else default
    except (TypeError, ValueError):
        return default


def support_email(settings):
    value = (settings.get('SUPPORT_EMAIL') if settings is not None else '') or 'support@evorove.com'
    return value.strip() or 'support@evorove.com'


def paypal_url(settings, plan):
    if plan not in PAID_PLANS or settings is None:
        return ''
    raw = (settings.get('PAYPAL_' + plan.upper() + '_URL') or '').strip()
    parsed = urlparse(raw)
    if parsed.scheme == 'https' and parsed.hostname:
        return raw
    return ''


def payment_links(settings):
    return {
        'paypal_starter_url': paypal_url(settings, 'starter'),
        'paypal_pro_url': paypal_url(settings, 'pro'),
        'support_email': support_email(settings),
        'payment_help': PAYMENT_HELP,
    }


def trial_ends_at_from(created_at=None, current=None):
    start = utc_date(created_at) or current or datetime.now(timezone.utc)
    return (start + timedelta(days=TRIAL_DAYS)).isoformat()


def is_on_trial(business):
    return field(business, 'plan') == 'trial' or field(business, 'subscription_status') == 'on_trial'


def trial_deadline(business):
    ends = utc_date(field(business, 'trial_ends_at'))
    if ends:
        return ends
    created = utc_date(field(business, 'created_at'))
    return created + timedelta(days=TRIAL_DAYS) if created else None


def trial_sends_used(db, business_id):
    return db.execute("SELECT count(*) FROM messages m JOIN people p ON p.id=m.person_id "
                      "WHERE p.business_id=? AND m.direction='out'", (business_id,)).fetchone()[0]


def trial_search_used(db, business_id):
    return db.execute("SELECT count(*) FROM log WHERE business_id=? AND event='trial_search'",
                      (business_id,)).fetchone()[0]


def trial_limit_text(plan_starts):
    return 'Trial limit reached. Your plan starts on ' + (plan_starts or 'the billing date') + '.'


def trial_view(business, settings, current=None):
    empty = {'days_left': None, 'limit_reached': False, 'plan_starts': None, 'search_blocked': False}
    if not business or not is_on_trial(business):
        return empty
    if settings is not None and is_client_zero(business, settings):
        return empty
    current = current or datetime.now(timezone.utc)
    ends = trial_deadline(business)
    seconds = (ends - current).total_seconds() if ends else None
    days_left = None if seconds is None else (0 if seconds <= 0 else ceil(seconds / 86400))
    plan_starts = ends.date().isoformat() if ends else None
    with connect(settings.db_path) as db:
        sends = trial_sends_used(db, business['id'])
        searches = trial_search_used(db, business['id'])
    send_cap = env_int(settings, 'TRIAL_MAX_SENDS', DEFAULT_TRIAL_SENDS)
    search_cap = env_int(settings, 'TRIAL_MAX_SEARCH_RUNS', DEFAULT_TRIAL_SEARCH_RUNS)
    search_blocked = searches >= search_cap
    return {'days_left': days_left, 'limit_reached': sends >= send_cap or search_blocked,
            'plan_starts': plan_starts, 'search_blocked': search_blocked}


def consume_trial_search(settings, business):
    if not is_on_trial(business) or is_client_zero(business, settings):
        return True
    cap = env_int(settings, 'TRIAL_MAX_SEARCH_RUNS', DEFAULT_TRIAL_SEARCH_RUNS)
    with connect(settings.db_path) as db:
        db.execute('BEGIN IMMEDIATE')
        if trial_search_used(db, business['id']) >= cap:
            return False
        db.execute("INSERT INTO log(business_id,event,created_at) VALUES (?,'trial_search',?)",
                   (business['id'], now()))
    return True


def trial_notice_due(business, current=None):
    if not is_on_trial(business):
        return False
    ends = trial_deadline(business)
    if not ends:
        return False
    delta = ends - (current or datetime.now(timezone.utc))
    return timedelta(0) < delta <= timedelta(hours=24)


def paid_through(business, current=None):
    current = current or datetime.now(timezone.utc)
    paid = utc_date(field(business, 'paid_until'))
    return paid is not None and current < paid


def entitled(business, current=None, *, client_zero_id=None, settings=None):
    # Client 0 always has access, subscription or not -- it never goes through
    # a paid checkout itself. `settings` is the normal path; `client_zero_id` stays for
    # callers (tests) that only have a bare business row, not a full Settings.
    if settings is not None and is_client_zero(business, settings):
        return True
    if client_zero_id and business['id'] == client_zero_id:
        return True
    current = current or datetime.now(timezone.utc)
    plan = field(business, 'plan')
    status = field(business, 'subscription_status')
    if paid_through(business, current):
        return plan in PAID_PLANS or status == 'active'
    if is_on_trial(business):
        ends = trial_deadline(business)
        return ends is not None and current < ends
    if plan in PAID_PLANS or (status == 'active' and plan != 'trial'):
        if field(business, 'paid_until'):
            return False
        if status == 'active':
            return True
        ends = utc_date(field(business, 'subscription_ends_at'))
        return status == 'cancelled' and ends is not None and current < ends
    return False


def payment_link_for(business, person_id: str) -> str:
    """Attach tenant-scoped checkout custom data to one person's offer URL."""
    raw = str(business.get("payment_link") or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme != "https" or not parsed.hostname or not person_id:
        return raw
    custom = {"checkout[custom][business_id]", "checkout[custom][person_id]"}
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
             if key not in custom]
    query.extend((("checkout[custom][business_id]", str(business["id"])),
                  ("checkout[custom][person_id]", str(person_id))))
    return urlunparse(parsed._replace(query=urlencode(query)))


def can_search(business, current=None, *, settings=None):
    # Client 0 can search regardless of `plan` -- it was never sold a Starter/Pro
    # plan of its own.
    if settings is not None and is_client_zero(business, settings):
        return True
    if not entitled(business, current, settings=settings):
        return False
    plan = field(business, 'plan')
    return plan == 'pro' or is_on_trial(business)


def require_search(business, *, settings=None):
    if not can_search(business, settings=settings):
        raise HTTPException(403, 'Lead search requires an active Pro subscription')


def require_operator(settings, user):
    if not is_client_zero({'id': user['business_id']}, settings):
        raise HTTPException(403, 'Owner access required')


def list_clients(settings):
    with connect(settings.db_path) as db:
        rows = db.execute(
            "SELECT b.id, b.name, b.plan, b.paid_until, b.payment_note, b.trial_ends_at, "
            "b.created_at, u.email FROM businesses b "
            "JOIN users u ON u.business_id=b.id AND u.role='owner' "
            "ORDER BY b.created_at, b.id").fetchall()
    return [dict(row) for row in rows]


def _stamp_after(base, days):
    return (base + timedelta(days=days)).isoformat()


def activate(settings, business_id, plan, note, actor_id):
    if plan not in PAID_PLANS:
        raise HTTPException(400, 'Unknown plan')
    note = (note or '').strip()[:500]
    stamp = datetime.now(timezone.utc)
    paid_until = _stamp_after(stamp, PAID_DAYS)
    with connect(settings.db_path) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT id FROM businesses WHERE id=?', (business_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'Client not found')
        db.execute(
            "UPDATE businesses SET plan=?, paid_until=?, payment_note=?, subscription_status='active', "
            "outreach_paused=0 WHERE id=?",
            (plan, paid_until, note or None, business_id))
        db.execute(
            "INSERT INTO log(business_id,event,detail,created_at) VALUES (?,?,?,?)",
            (business_id, 'admin_activate_' + plan,
             f'actor={actor_id}; paid_until={paid_until}; note={note}', now()))
    return paid_until


def extend(settings, business_id, note, actor_id):
    note = (note or '').strip()[:500]
    current = datetime.now(timezone.utc)
    with connect(settings.db_path) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT plan, paid_until FROM businesses WHERE id=?', (business_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'Client not found')
        if row['plan'] not in PAID_PLANS:
            raise HTTPException(400, 'Activate a paid plan before extending')
        existing = utc_date(row['paid_until'])
        start = existing if existing and existing > current else current
        paid_until = _stamp_after(start, PAID_DAYS)
        db.execute(
            "UPDATE businesses SET paid_until=?, payment_note=?, subscription_status='active', "
            "outreach_paused=0 WHERE id=?",
            (paid_until, note or None, business_id))
        db.execute(
            "INSERT INTO log(business_id,event,detail,created_at) VALUES (?,?,?,?)",
            (business_id, 'admin_extend',
             f'actor={actor_id}; paid_until={paid_until}; note={note}', now()))
    return paid_until


def pause_if_lapsed(settings, business, current=None):
    if is_client_zero(business, settings):
        return False
    if entitled(business, current, settings=settings):
        return False
    if int(field(business, 'outreach_paused') or 0):
        return False
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET outreach_paused=1 WHERE id=?', (business['id'],))
        db.execute("INSERT INTO log(business_id,event,detail,created_at) VALUES (?,'billing_paused',?,?)",
                   (business['id'], field(business, 'plan') or '', now()))
    business['outreach_paused'] = 1
    return True


def reminder_due(business, current=None):
    if field(business, 'plan') not in PAID_PLANS:
        return False
    paid = utc_date(field(business, 'paid_until'))
    if not paid:
        return False
    current = current or datetime.now(timezone.utc)
    delta = paid - current
    return timedelta(0) < delta <= timedelta(days=REMINDER_DAYS)


def payment_reminder_url(settings, business):
    plan = field(business, 'plan')
    return paypal_url(settings, plan) or (settings.base_url.rstrip('/') + '/app/billing')
