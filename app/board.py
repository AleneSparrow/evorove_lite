"""Tenant-scoped board queries and owner configuration."""
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from itsdangerous import URLSafeSerializer, BadSignature

from . import people_card, search
from .db import connect, now
from .settings import encrypt_password

STAGES = (('cold', 'Cold'), ('in_progress', 'In progress'), ('offer_made', 'Offer made'), ('done', 'Done'))


def business(settings, business_id):
    with connect(settings.db_path) as db:
        row = db.execute('SELECT * FROM businesses WHERE id=?', (business_id,)).fetchone()
    if not row:
        raise HTTPException(404, 'Business not found')
    # Encrypted secrets are never returned to the presentation layer.
    return {key: value for key, value in dict(row).items() if not key.endswith('_enc')}


def columns(settings, business_id):
    with connect(settings.db_path) as db:
        tz_name = _business_timezone(db, business_id)
        rows = db.execute('SELECT * FROM people WHERE business_id=? ORDER BY updated_at DESC, id', (business_id,)).fetchall()
        booked = {}
        for item in db.execute(
                "SELECT * FROM meetings WHERE business_id=? AND status='booked' AND starts_at IS NOT NULL "
                'ORDER BY starts_at DESC, created_at DESC, id DESC', (business_id,)):
            booked.setdefault(item['person_id'], _public_meeting(item, tz_name))
    return [{'stage': stage, 'title': title, 'people': [
        {**dict(row), 'email': people_card.shown_email(row['email']), 'meeting': booked.get(row['id'])}
        for row in rows if row['stage'] == stage
    ]} for stage, title in STAGES]


def _business_timezone(db, business_id):
    row = db.execute('SELECT calendar_timezone FROM businesses WHERE id=?', (business_id,)).fetchone()
    return (row['calendar_timezone'] if row else None) or 'America/New_York'


def format_meeting_start(starts_at, tz_name=None):
    """Card date from starts_at (UTC ISO-8601) in the business calendar timezone."""
    if not starts_at:
        return ''
    try:
        stamp = datetime.fromisoformat(str(starts_at).replace('Z', '+00:00'))
    except ValueError:
        return ''
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    else:
        stamp = stamp.astimezone(timezone.utc)
    try:
        zone = ZoneInfo(tz_name) if tz_name else timezone.utc
    except Exception:
        zone = timezone.utc
    local = stamp.astimezone(zone)
    hour = local.strftime('%I').lstrip('0') or '12'
    abbrev = local.tzname() or getattr(zone, 'key', None) or 'UTC'
    return f'{local.strftime("%b")} {local.day}, {hour}:{local.strftime("%M")} {local.strftime("%p")} {abbrev}'


def _public_meeting(row, tz_name=None):
    if not row or not row['starts_at']:
        return None
    meeting = dict(row)
    meeting['when'] = format_meeting_start(meeting['starts_at'], tz_name)
    if urlparse(meeting.get('meet_link') or '').scheme not in {'http', 'https'}:
        meeting['meet_link'] = None
    return meeting


def _booked_meeting(db, business_id, person_id):
    return _public_meeting(db.execute(
        "SELECT * FROM meetings WHERE business_id=? AND person_id=? AND status='booked' "
        'AND starts_at IS NOT NULL ORDER BY starts_at DESC, created_at DESC, id DESC LIMIT 1',
        (business_id, person_id)).fetchone(), _business_timezone(db, business_id))


def person(settings, business_id, person_id):
    with connect(settings.db_path) as db:
        row = db.execute('SELECT * FROM people WHERE business_id=? AND id=?', (business_id, person_id)).fetchone()
        if not row:
            raise HTTPException(404, 'Person not found')
        messages = [dict(item) for item in db.execute('SELECT * FROM messages WHERE person_id=? ORDER BY created_at,id', (person_id,))]
        meeting = _booked_meeting(db, business_id, person_id)
    result = dict(row)
    result['messages'] = messages
    result['meeting'] = meeting
    result['website_chat'] = result['source_url'] == 'website-chat'
    result['owner_supplied'] = result['source_url'] == 'owner'
    result['email'] = people_card.shown_email(result.get('email'))
    for key in ('source_url', 'website'):
        if urlparse(result.get(key) or '').scheme not in {'http', 'https'}:
            result[key] = None
    return result


def last_search(settings, business_id):
    with connect(settings.db_path) as db:
        row = db.execute("SELECT * FROM runs WHERE business_id=? AND kind='search' ORDER BY started_at DESC,id DESC LIMIT 1", (business_id,)).fetchone()
    return dict(row) if row else None


def relative_time(value, moment=None):
    """A short, human time for the board -- never the raw ISO timestamp."""
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return ''
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    seconds = max(0, int(((moment or datetime.now(timezone.utc)) - stamp).total_seconds()))
    if seconds < 60:
        return 'just now'
    minutes = seconds // 60
    if minutes < 60:
        return f'{minutes} min ago'
    hours = minutes // 60
    if hours < 24:
        return f'{hours} h ago'
    return f'{hours // 24} d ago'


def funnel_summary(funnel_json):
    """Companies checked and the most common rejection reason, in plain
    words -- never the technical key -- for a search that found nobody."""
    try:
        counts = json.loads(funnel_json or '{}')
    except (TypeError, ValueError):
        counts = {}
    checked = int(counts.get('returned') or 0)
    reasons = {key: value for key, value in counts.items() if key in search.FUNNEL_REASONS and value}
    reason = search.FUNNEL_REASONS[max(reasons, key=reasons.get)] if reasons else ''
    return checked, reason


def save_settings(settings, business_id, fields):
    values = {key: fields.get(key, '').strip() for key in (
        'offer_text', 'payment_link', 'postal_address', 'sender_name', 'smtp_host', 'smtp_user',
        'imap_host', 'imap_user', 'quiet_start', 'quiet_end', 'brief')}
    if not 10 <= len(values['postal_address']) <= 1000:
        raise HTTPException(400, 'Postal address must contain 10–1000 characters')
    if values['payment_link'] and (urlparse(values['payment_link']).scheme != 'https' or not urlparse(values['payment_link']).hostname):
        raise HTTPException(400, 'Payment link must be an HTTPS URL')
    for key in ('quiet_start', 'quiet_end'):
        if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', values[key]):
            raise HTTPException(400, 'Quiet hours must use HH:MM')
    try:
        values['daily_cap'] = int(fields.get('daily_cap', '20'))
        values['smtp_port'] = int(fields.get('smtp_port') or '587')
        values['imap_port'] = int(fields.get('imap_port') or '993')
        if not 1 <= values['daily_cap'] <= 1000 or not all(1 <= values[key] <= 65535 for key in ('smtp_port', 'imap_port')):
            raise ValueError()
    except ValueError:
        raise HTTPException(400, 'Invalid daily cap or mail port') from None
    values['outreach_paused'] = int(fields.get('outreach_paused') == 'on')
    if 'widget_sites' in fields:
        from . import widget
        values['widget_sites'] = widget.sites_text(fields.get('widget_sites', ''))
        values['widget_enabled'] = int(fields.get('widget_enabled') == 'on')
        values['widget_notify'] = int(fields.get('widget_notify') == 'on')
        values['widget_chat_link'] = int(fields.get('widget_chat_link') == 'on')
        values['widget_accent'] = widget.accent_value(fields.get('widget_accent'))
    for protocol in ('smtp', 'imap'):
        password = fields.get(protocol + '_password', '')
        if password:
            values[protocol + '_password_enc'] = encrypt_password(settings, password)
    with connect(settings.db_path) as db:
        db.execute('BEGIN IMMEDIATE')
        previous = db.execute('SELECT * FROM businesses WHERE id=?', (business_id,)).fetchone()
        if previous:
            def changed(key):
                return (previous[key] or '').strip() != values[key]
            if any(changed(key) for key in ('imap_host', 'imap_user')):
                values.update(imap_last_uid=None, imap_uidvalidity=None)
            if any(changed(key) for key in ('smtp_host', 'smtp_user', 'imap_host', 'imap_user')):
                values.update(mailbox_first_sent_at=None, mailbox_generation=previous['mailbox_generation'] + 1)
        db.execute('UPDATE businesses SET ' + ','.join(key + '=?' for key in values) + ' WHERE id=?', (*values.values(), business_id))


FUNNEL = (
    ('found', 'Found'),
    ('letters', 'First letters'),
    ('replies', 'Replied'),
    ('offers', 'Reached an offer'),
    ('paid', 'Paid'),
    ('unsubscribed', 'Unsubscribed'),
)
USAGE = (('tokens', 'Tokens'), ('searches', 'Searches'))


def _window_starts(current):
    moment = current.astimezone(timezone.utc)
    return (
        ('Today', moment.replace(hour=0, minute=0, second=0, microsecond=0)),
        ('7 days', moment - timedelta(days=7)),
        ('30 days', moment - timedelta(days=30)),
    )


def _since_counts(db, business_id, since):
    people = 'SELECT count(*) FROM people WHERE business_id=? AND created_at>=?'
    outbound = ("SELECT count(*) FROM messages m JOIN people p ON p.id=m.person_id "
                "WHERE p.business_id=? AND m.direction='out' AND lower(m.move)=? AND m.created_at>=?")
    inbound = ("SELECT count(*) FROM messages m JOIN people p ON p.id=m.person_id "
               "WHERE p.business_id=? AND m.direction='in' AND m.created_at>=?")
    return {
        'found': db.execute(people, (business_id, since)).fetchone()[0],
        'letters': db.execute(outbound, (business_id, 'greet', since)).fetchone()[0],
        'replies': db.execute(inbound, (business_id, since)).fetchone()[0],
        'offers': db.execute(outbound, (business_id, 'offer', since)).fetchone()[0],
        'paid': db.execute('SELECT count(*) FROM payments WHERE business_id=? AND test_mode=0 AND created_at>=?', (business_id, since)).fetchone()[0],
        'unsubscribed': db.execute("SELECT count(*) FROM suppressions WHERE business_id=? AND lower(reason)='unsubscribe' AND created_at>=?", (business_id, since)).fetchone()[0],
        'tokens': db.execute('SELECT COALESCE(SUM(COALESCE(tokens_in,0)+COALESCE(tokens_out,0)),0) FROM runs WHERE business_id=? AND started_at>=?', (business_id, since)).fetchone()[0],
        'searches': db.execute("SELECT count(*) FROM runs WHERE business_id=? AND kind='search' AND started_at>=?", (business_id, since)).fetchone()[0],
    }


def _rate(count, previous):
    if previous == 0:
        return None
    return f'{round(100 * count / previous, 1):.1f}'


def metrics(settings, business_id, current=None):
    """Activity in UTC windows. A percent is this step divided by the step above it."""
    current = current or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError('metrics current must be timezone-aware')
    with connect(settings.db_path) as db:
        columns = [{'label': label, **_since_counts(db, business_id, start.isoformat())} for label, start in _window_starts(current)]
    rows, previous = [], None
    for key, label in FUNNEL:
        rows.append({'label': label, 'cells': [
            {'count': column[key], 'rate': None if previous is None else _rate(column[key], column[previous])}
            for column in columns]})
        previous = key
    rows.extend({'label': label, 'cells': [{'count': column[key], 'rate': None} for column in columns]} for key, label in USAGE)
    return {'columns': [column['label'] for column in columns], 'rows': rows}


PERIODS = (('7', '7 days'), ('30', '30 days'), ('90', '90 days'), ('all', 'All time'))
OWN_CONTACTS = " AND p.source_url='owner'"
FOUND_BY_SEARCH = " AND p.source_url!='owner'"


def parse_period(value):
    return value if value in {key for key, _ in PERIODS} else '30'


def money(cents):
    return f'${(cents or 0) / 100:,.2f}'


def _period_since(period, current):
    days = {'7': 7, '30': 30, '90': 90}.get(period)
    return None if days is None else (current - timedelta(days=days)).isoformat()


def _event_counts(db, business_id, since, source=''):
    """Counts from people, messages (sent/inbound/offer), payments and meetings — never from log."""
    people_time = ' AND p.created_at>=?' if since else ''
    message_time = ' AND m.created_at>=?' if since else ''
    payment_time = ' AND pay.created_at>=?' if since else ''
    meeting_time = ' AND meet.created_at>=?' if since else ''
    args = (business_id, since) if since else (business_id,)
    people = f'FROM people p WHERE p.business_id=?{source}'
    mail = ("FROM messages m JOIN people p ON p.id=m.person_id "
            f"WHERE p.business_id=?{source}")
    sent = db.execute(f"SELECT count(*) {mail} AND m.direction='out'{message_time}", args).fetchone()[0]
    replies = db.execute(f"SELECT count(*) {mail} AND m.direction='in'{message_time}", args).fetchone()[0]
    paid = db.execute(
        "SELECT count(*), COALESCE(SUM(pay.amount_cents),0) FROM payments pay "
        f"JOIN people p ON p.id=pay.person_id WHERE pay.business_id=? AND pay.test_mode=0{source}{payment_time}",
        args).fetchone()
    funnel, previous = [], None
    for stage, title in STAGES:
        stage_args = (business_id, stage, since) if since else (business_id, stage)
        count = db.execute(f'SELECT count(*) {people} AND p.stage=?{people_time}', stage_args).fetchone()[0]
        funnel.append({'stage': stage, 'title': title, 'count': count,
                       'rate': None if previous is None else _rate(count, previous)})
        previous = count
    meet_from = ("FROM meetings meet JOIN people p ON p.id=meet.person_id "
                 f"WHERE meet.business_id=? AND meet.status='booked'{source}{meeting_time}" if source else
                 f"FROM meetings meet WHERE meet.business_id=? AND meet.status='booked'{meeting_time}")
    return {
        'people_added': db.execute(f'SELECT count(*) {people}{people_time}', args).fetchone()[0],
        'emails_sent': sent,
        'replies': replies,
        'reply_rate': _rate(replies, sent),
        'in_progress': next(step['count'] for step in funnel if step['stage'] == 'in_progress'),
        'offers_sent': db.execute(f"SELECT count(*) {mail} AND lower(m.move)='offer'{message_time}", args).fetchone()[0],
        'payments_count': paid[0],
        'payments_cents': paid[1],
        'payments_amount': money(paid[1]),
        'meetings_booked': db.execute(f'SELECT count(*) {meet_from}', args).fetchone()[0],
        'funnel': funnel,
    }


def dashboard(settings, business_id, period='30', current=None):
    """Owner-facing results for one business from messages/payments/people/meetings, not log."""
    period = parse_period(period)
    current = current or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError('dashboard current must be timezone-aware')
    since = _period_since(period, current.astimezone(timezone.utc))
    with connect(settings.db_path) as db:
        calendar = db.execute('SELECT calendar_connected FROM businesses WHERE id=?', (business_id,)).fetchone()
        totals = _event_counts(db, business_id, since)
        empty = db.execute('SELECT count(*) FROM people WHERE business_id=?', (business_id,)).fetchone()[0] == 0
        sources = (
            {'key': 'own', 'label': 'Your contacts', **_event_counts(db, business_id, since, OWN_CONTACTS)},
            {'key': 'search', 'label': 'Found by search', **_event_counts(db, business_id, since, FOUND_BY_SEARCH)},
        )
    return {
        'period': period,
        'periods': PERIODS,
        'empty': empty,
        'calendar_connected': bool(calendar and calendar[0]),
        **totals,
        'sources': sources,
    }


def unsubscribe_token(settings, business_id, person_id):
    return URLSafeSerializer(settings.secret, salt='unsubscribe').dumps([business_id, person_id])


def unsubscribe(settings, token, *, apply=False):
    try:
        business_id, person_id = URLSafeSerializer(settings.secret, salt='unsubscribe').loads(token)
    except (BadSignature, ValueError, TypeError):
        raise HTTPException(404, 'Invalid unsubscribe link') from None
    with connect(settings.db_path) as db:
        row = db.execute('SELECT email FROM people WHERE business_id=? AND id=?', (business_id, person_id)).fetchone()
        if not row:
            raise HTTPException(404, 'Invalid unsubscribe link')
        if apply:
            db.execute('INSERT OR IGNORE INTO suppressions VALUES (?,?,?,?)', (business_id, row['email'].lower(), 'unsubscribe', now()))
    return row['email']
