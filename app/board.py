"""Tenant-scoped board queries and owner configuration."""
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from itsdangerous import URLSafeSerializer, BadSignature

from . import people_card, search
from .db import connect, now

# Stage 'cold' is shown to the owner as "Leads"; the stored value stays 'cold'.
STAGES = (('cold', 'Leads'), ('in_progress', 'In progress'), ('offer_made', 'Offer made'), ('done', 'Done'))
STAGE_LABELS = dict(STAGES)
STAGE_KEYS = {stage for stage, _ in STAGES}
BOARD_PAGE_SIZE = 50
TABLE_PAGE_SIZE = 100
# Every column a CRM stage table or the Contacts table can sort by, mapped to
# a real, whitelisted SQL expression -- never built from the request directly.
SORT_COLUMNS = {
    'company': 'lower(company)', 'industry': 'lower(industry)', 'website': 'lower(website)',
    'contact_person': 'lower(name)', 'email': 'lower(email)', 'phone': 'lower(phone)',
    'stage': "CASE stage WHEN 'cold' THEN 0 WHEN 'in_progress' THEN 1 WHEN 'offer_made' THEN 2 "
             "WHEN 'done' THEN 3 ELSE 4 END",
    'last_action': 'updated_at',
}


def business(settings, business_id):
    with connect(settings.db_path) as db:
        row = db.execute('SELECT * FROM businesses WHERE id=?', (business_id,)).fetchone()
    if not row:
        raise HTTPException(404, 'Business not found')
    # Encrypted secrets are never returned to the presentation layer.
    return {key: value for key, value in dict(row).items() if not key.endswith('_enc')}


def source_label(row):
    """What the card popover shows for where a contact came from."""
    row = dict(row)
    if (row.get('lead_source') or '') == 'parser':
        return 'Parser'
    src = (row.get('source_url') or '').strip()
    if src == 'owner':
        return 'Added manually'
    if src == 'website-chat':
        return 'Website chat'
    return 'Found by search' if src else ''


def _card(row):
    row = dict(row)
    return {
        'id': row['id'], 'label': lead_label(row), 'contact': contact_person(row),
        'industry': (row.get('industry') or '').strip(),
        'website': site_domain(row.get('website')), 'website_href': site_href(row.get('website')),
        'email': people_card.shown_email(row.get('email')) or '', 'phone': (row.get('phone') or '').strip(),
        'source': source_label(row), 'stage': row.get('stage'),
        'last_reply': (row.get('last_reply_body') or '').strip(),
        'last_reply_relative': relative_time(row['last_reply_at']) if row.get('last_reply_at') else '',
    }


def columns(settings, business_id):
    """Every stage, as a compact list for the board: a company name a row,
    newest-first, capped at BOARD_PAGE_SIZE with a link to the stage's own
    full-screen table for the rest -- no big card decks, no board-side
    conversation panel."""
    with connect(settings.db_path) as db:
        counts = {stage: db.execute('SELECT count(*) FROM people WHERE business_id=? AND stage=?',
                                    (business_id, stage)).fetchone()[0] for stage, _ in STAGES}
        rows_by_stage = {stage: db.execute(
            '''SELECT *,
               (SELECT body FROM messages WHERE person_id=people.id AND direction='in'
                ORDER BY created_at DESC LIMIT 1) AS last_reply_body,
               (SELECT created_at FROM messages WHERE person_id=people.id AND direction='in'
                ORDER BY created_at DESC LIMIT 1) AS last_reply_at
               FROM people WHERE business_id=? AND stage=? ORDER BY updated_at DESC, id DESC LIMIT ?''',
            (business_id, stage, BOARD_PAGE_SIZE)).fetchall() for stage, _ in STAGES}
    result = []
    for stage, title in STAGES:
        count = counts[stage]
        result.append({'stage': stage, 'title': title, 'count': count,
                       'more': max(0, count - BOARD_PAGE_SIZE),
                       'people': [_card(row) for row in rows_by_stage[stage]]})
    return result


def move_stage(settings, business_id, person_id, stage):
    """The owner overriding the pipeline by hand, from the CRM card popover."""
    if stage not in STAGE_KEYS:
        raise HTTPException(400, 'Choose a real stage')
    with connect(settings.db_path) as db:
        row = db.execute('SELECT id FROM people WHERE id=? AND business_id=?', (person_id, business_id)).fetchone()
        if not row:
            raise HTTPException(404, 'Person not found')
        db.execute('UPDATE people SET stage=?, updated_at=? WHERE id=?', (stage, now(), person_id))


def emails_sent_today(settings, business_id, moment=None):
    start = (moment or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0).isoformat()
    with connect(settings.db_path) as db:
        return db.execute(
            "SELECT count(*) FROM messages m JOIN people p ON p.id=m.person_id "
            "WHERE p.business_id=? AND m.direction='out' AND m.created_at>=?",
            (business_id, start)).fetchone()[0]


def sidebar(settings, business_id, user=None):
    """Context every cabinet page's shell needs: the agent card, the unread
    badge, and the avatar's letter -- computed once per request instead of
    separately in each route."""
    from . import business_setup, messages_view
    biz = business(settings, business_id)
    name = ((user or {}).get('display_name') or '').strip() or (biz.get('name') or '').strip() or 'A'
    return {
        'business': biz,
        'unread_count': messages_view.unread_count(settings, business_id),
        'emails_sent_today': emails_sent_today(settings, business_id),
        'has_mailing_address': business_setup.has_mailing_address(biz),
        'avatar_letter': name[:1].upper(),
        'avatar_photo': bool((user or {}).get('photo_path')),
    }


def crm_subheading(business):
    """The CRM header's "niche, region" line -- whatever of the two the owner
    has actually set; empty when neither is."""
    from . import business_setup
    row = dict(business)
    chosen = business_setup.niche(row.get('niche')) if row.get('niche') else None
    parts = [part for part in (chosen['label'] if chosen else '', (row.get('service_area') or '').strip()) if part]
    return ', '.join(parts)


def crm_kpis(settings, business_id, current=None):
    """The CRM header's four numbers: real counts, each with a plain-word caption."""
    current = current or datetime.now(timezone.utc)
    week_ago = (current - timedelta(days=7)).isoformat()
    month_start = current.astimezone(timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
    with connect(settings.db_path) as db:
        counts = {stage: db.execute('SELECT count(*) FROM people WHERE business_id=? AND stage=?',
                                    (business_id, stage)).fetchone()[0] for stage, _ in STAGES}
        new_this_week = db.execute(
            "SELECT count(*) FROM people WHERE business_id=? AND stage='cold' AND created_at>=?",
            (business_id, week_ago)).fetchone()[0]
        replied_today = db.execute(
            "SELECT count(DISTINCT p.id) FROM messages m JOIN people p ON p.id=m.person_id "
            "WHERE p.business_id=? AND p.stage='in_progress' AND m.direction='in' "
            "AND m.created_at>=?", (business_id, current.astimezone(timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0).isoformat())).fetchone()[0]
        won_this_month, won_cents = db.execute(
            "SELECT count(*), COALESCE(SUM(amount_cents),0) FROM payments "
            "WHERE business_id=? AND test_mode=0 AND created_at>=?",
            (business_id, month_start)).fetchone()
    return [
        {'label': 'New leads', 'value': counts['cold'],
         'note': f'{new_this_week} added this week' if new_this_week else 'None added this week'},
        {'label': 'In conversation', 'value': counts['in_progress'],
         'note': f'{replied_today} replied today' if replied_today else 'Waiting on replies'},
        {'label': 'Offers sent', 'value': counts['offer_made'], 'note': 'Waiting for an answer'},
        {'label': 'Won this month', 'value': won_this_month,
         'note': f'{money(won_cents)} in new contracts' if won_cents else 'No contracts yet'},
    ]


def site_domain(url):
    """acme.com from https://www.acme.com/about -- what the owner reads as the website."""
    text = (url or '').strip()
    if not text:
        return ''
    host = urlparse(text if '://' in text else 'https://' + text).hostname or ''
    return host[4:] if host.startswith('www.') else host


def site_href(url):
    """A safe link for a website: its own http(s) URL, or https:// + domain."""
    text = (url or '').strip()
    if not text:
        return None
    if urlparse(text).scheme in {'http', 'https'}:
        return text if urlparse(text).hostname else None
    domain = site_domain(text)
    return 'https://' + domain if domain and '.' in domain and ' ' not in text else None


def lead_label(row):
    """Company, else the website's domain, else the email shown in the cabinet."""
    return ((row['company'] or '').strip() or site_domain(row['website'])
            or people_card.shown_email(row['email']) or '')


def contact_person(row):
    return ', '.join(part for part in ((row['name'] or '').strip(), (row['role'] or '').strip()) if part)


def human_date(value, settings, moment=None):
    """"12:02" today, "Dec 22, 12:02" this year, "Dec 22, 2025" earlier --
    always in the owner's own timezone (TIMEZONE_OWNER), never a raw ISO stamp."""
    from . import guards
    try:
        stamp = datetime.fromisoformat((value or '').replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return ''
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    zone = ZoneInfo(settings.get('TIMEZONE_OWNER', guards.DEFAULT_OWNER_ZONE))
    local = stamp.astimezone(zone)
    today = (moment or datetime.now(timezone.utc)).astimezone(zone)
    if local.date() == today.date():
        return local.strftime('%H:%M')
    if local.year == today.year:
        return f'{local.strftime("%b")} {local.day}, {local.strftime("%H:%M")}'
    return f'{local.strftime("%b")} {local.day}, {local.year}'


def human_day(value, settings, moment=None):
    """"Dec 22" in the current year, "Dec 22, 2025" otherwise -- a bare
    date (no time), for compact rows like the Settings missing-facts list."""
    from . import guards
    try:
        stamp = datetime.fromisoformat((value or '').replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return ''
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    zone = ZoneInfo(settings.get('TIMEZONE_OWNER', guards.DEFAULT_OWNER_ZONE))
    local = stamp.astimezone(zone)
    today = (moment or datetime.now(timezone.utc)).astimezone(zone)
    if local.year == today.year:
        return f'{local.strftime("%b")} {local.day}'
    return f'{local.strftime("%b")} {local.day}, {local.year}'


def people_table(settings, business_id, *, stage=None, query='', sort='last_action', direction='desc',
                 page=1, moment=None):
    """A sortable, searchable, paginated table of people: one stage's own
    full-screen CRM table when `stage` is given, or every stage at once for
    the Contacts tab when it is None."""
    from . import business_setup
    sort = sort if sort in SORT_COLUMNS else 'last_action'
    direction = 'ASC' if direction == 'asc' else 'DESC'
    order_sql = SORT_COLUMNS[sort]
    needle = (query or '').strip()
    where, args = ['business_id=?'], [business_id]
    if stage:
        where.append('stage=?')
        args.append(stage)
    if needle:
        where.append('(lower(company) LIKE ? OR lower(name) LIKE ?)')
        like = '%' + needle.lower() + '%'
        args += [like, like]
    where_sql = ' AND '.join(where)
    with connect(settings.db_path) as db:
        total = db.execute(f'SELECT count(*) FROM people WHERE {where_sql}', args).fetchone()[0]
        pages = max(1, -(-total // TABLE_PAGE_SIZE))
        try:
            page = int(page)
        except (TypeError, ValueError):
            page = 1
        if not 1 <= page <= pages:
            page = 1
        rows = db.execute(
            f'SELECT * FROM people WHERE {where_sql} ORDER BY {order_sql} {direction}, id DESC LIMIT ? OFFSET ?',
            [*args, TABLE_PAGE_SIZE, (page - 1) * TABLE_PAGE_SIZE]).fetchall()
        niche_row = db.execute('SELECT niche FROM businesses WHERE id=?', (business_id,)).fetchone()
    chosen = business_setup.niche(niche_row['niche'] if niche_row else None)
    fallback_industry = chosen['label'] if chosen else ''
    people = [{
        'id': row['id'],
        'company': lead_label(row),
        'industry': (row['industry'] or '').strip() or fallback_industry,
        'website': site_domain(row['website']),
        'website_href': site_href(row['website']),
        'contact_person': contact_person(row),
        'contact_name': (row['name'] or '').strip(),
        'contact_role': (row['role'] or '').strip(),
        'email': people_card.shown_email(row['email']) or '',
        'phone': (row['phone'] or '').strip(),
        'stage': STAGE_LABELS.get(row['stage'], row['stage']),
        'last_action': human_date(row['updated_at'], settings, moment),
    } for row in rows]
    return {'people': people, 'total': total, 'page': page, 'pages': pages,
            'previous': page - 1 if page > 1 else None, 'next': page + 1 if page < pages else None,
            'sort': sort, 'direction': direction.lower(), 'query': needle, 'stage': stage,
            'stage_title': STAGE_LABELS.get(stage, '')}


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
    result['stage_label'] = STAGE_LABELS.get(result['stage'], (result['stage'] or '').replace('_', ' '))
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


def search_text(business):
    """What search reads as the owner's brief. A legacy brief wins; otherwise the niche
    and keywords from Business setup stand in for it: "<niche label>: kw1, kw2, ..."."""
    from . import business_setup
    row = dict(business)
    brief = (row.get('brief') or '').strip()
    if brief:
        return brief
    words = business_setup.stored_keywords(row)
    if not words:
        return ''
    chosen = business_setup.niche(row.get('niche'))
    return (chosen['label'] + ': ' if chosen else '') + ', '.join(words)


def save_settings(settings, business_id, fields):
    """Business setup and the website widget post to the same URL from separate forms.
    Each part is saved only when its form sent it, so one never blanks the other.
    Offer text, payment link, brief, SMTP/IMAP, daily cap, quiet hours and the pause
    flag are no longer on this form; their stored values are left exactly as they are."""
    from . import business_setup
    values = {}
    with connect(settings.db_path) as db:
        current = db.execute('SELECT * FROM businesses WHERE id=?', (business_id,)).fetchone()
    if not current:
        raise HTTPException(404, 'Business not found')
    if 'postal_address' in fields:
        values.update(business_setup.form_values(settings, current, fields))
    if 'widget_sites' in fields:
        from . import widget
        values['widget_sites'] = widget.sites_text(fields.get('widget_sites', ''))
        values['widget_enabled'] = int(fields.get('widget_enabled') == 'on')
        values['widget_notify'] = int(fields.get('widget_notify') == 'on')
        values['widget_chat_link'] = int(fields.get('widget_chat_link') == 'on')
        values['widget_accent'] = widget.accent_value(fields.get('widget_accent'))
    if not values:
        return
    with connect(settings.db_path) as db:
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
