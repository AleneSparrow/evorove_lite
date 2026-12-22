"""Owner notifications; errors never include provider URLs or exception text."""
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from .db import connect, now

PHONE_RE = re.compile(r'(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}\b')
TIME_RE = re.compile(r'\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b', re.I)
DEADLINE_RE = re.compile(r'\b(?:by|before|no later than)\s+(?:the\s+)?\w+(?:\s+\d{1,2}(?:st|nd|rd|th)?)?', re.I)
ATTACHMENT_RE = re.compile(r'\battach(?:ed|ment)\b', re.I)


def extract_summary(text):
    """Phone, time, deadline and attachment mention -- read by regex, never
    guessed -- so a handoff task never asks the owner to re-read the whole
    email to find what the customer actually gave."""
    text = text or ''
    phone = PHONE_RE.search(text)
    time_ = TIME_RE.search(text)
    deadline = DEADLINE_RE.search(text)
    return {'phone': phone.group(0) if phone else '', 'time': time_.group(0) if time_ else '',
            'deadline': deadline.group(0).strip() if deadline else '',
            'has_attachment': bool(ATTACHMENT_RE.search(text))}


def failure_alert(settings, business_id, kind, error_type):
    """Record a failed job in the log. Only the job kind and the error class name -- never
    the exception text, which can carry provider URLs or secrets."""
    with connect(settings.db_path) as db:
        db.execute("INSERT INTO log(business_id,event,detail,created_at) VALUES (?,'job_failed',?,?)",
                   (business_id, f'{kind}: {error_type}'[:200], now()))
    return True


def system_email(settings, recipient, subject, body):
    """Owner-facing mail through Resend (SYSTEM_SMTP_*). Never log the body."""
    message = EmailMessage()
    message['From'] = settings.get('SYSTEM_SMTP_FROM', 'dev@localhost')
    message['To'] = recipient
    message['Subject'] = subject
    message.set_content(body)
    host = settings.get('SYSTEM_SMTP_HOST')
    if not host:
        if urlparse(settings.base_url).hostname not in {'localhost', '127.0.0.1'}:
            raise RuntimeError('System SMTP is not configured')
        mailbox = Path('.local/mailbox')
        mailbox.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = mailbox / (str(uuid4()) + '.eml')
        with open(path, 'x', opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
            file.write(message.as_string())
        return True
    with smtplib.SMTP(host, int(settings.get('SYSTEM_SMTP_PORT', '587')), timeout=15) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        if settings.get('SYSTEM_SMTP_USER'):
            smtp.login(settings.get('SYSTEM_SMTP_USER'), settings.get('SYSTEM_SMTP_PASSWORD'))
        smtp.send_message(message)
    return True


def owner_email(settings, business_id, subject, body):
    with connect(settings.db_path) as db:
        row = db.execute("SELECT email FROM users WHERE business_id=? AND role='owner' ORDER BY created_at",
                         (business_id,)).fetchone()
    if not row:
        return False
    return system_email(settings, row['email'], subject, body)


def trial_ending(settings, business, current=None):
    from . import billing
    if not billing.trial_notice_due(business, current):
        return False
    detail = business.get('trial_ends_at') or ''
    with connect(settings.db_path) as db:
        if db.execute("SELECT 1 FROM log WHERE business_id=? AND event='trial_ending_notice' AND detail=?",
                      (business['id'], detail)).fetchone():
            return True
        owner = db.execute("SELECT * FROM users WHERE business_id=? AND role='owner'", (business['id'],)).fetchone()
    if not owner:
        return False
    url = settings.base_url.rstrip('/') + '/app/billing'
    system_email(settings, owner['email'], 'Your trial ends tomorrow',
                 'Your trial ends tomorrow.\n\nChoose a plan:\n' + url + '\n')
    with connect(settings.db_path) as db:
        if db.execute("SELECT 1 FROM log WHERE business_id=? AND event='trial_ending_notice' AND detail=?",
                      (business['id'], detail)).fetchone():
            return True
        db.execute("INSERT INTO log(business_id,event,detail,created_at) VALUES (?,'trial_ending_notice',?,?)",
                   (business['id'], detail, now()))
    return True


def payment_reminder(settings, business, current=None):
    from . import billing
    if not billing.reminder_due(business, current):
        return False
    detail = business.get('paid_until') or ''
    with connect(settings.db_path) as db:
        if db.execute("SELECT 1 FROM log WHERE business_id=? AND event='payment_reminder' AND detail=?",
                      (business['id'], detail)).fetchone():
            return True
        owner = db.execute("SELECT email FROM users WHERE business_id=? AND role='owner' ORDER BY created_at LIMIT 1",
                           (business['id'],)).fetchone()
    if not owner:
        return False
    url = billing.payment_reminder_url(settings, business)
    system_email(settings, owner['email'], 'Your Evorove plan renews soon',
                 'Your paid period ends on ' + detail[:10] + '.\n\nRenew here:\n' + url + '\n')
    with connect(settings.db_path) as db:
        if db.execute("SELECT 1 FROM log WHERE business_id=? AND event='payment_reminder' AND detail=?",
                      (business['id'], detail)).fetchone():
            return True
        db.execute("INSERT INTO log(business_id,event,detail,created_at) VALUES (?,'payment_reminder',?,?)",
                   (business['id'], detail, now()))
    return True


def calendar_reconnect(settings, business_id):
    """One Resend note when Google Calendar stops working. Never mention it to the buyer."""
    with connect(settings.db_path) as db:
        if db.execute("SELECT 1 FROM log WHERE business_id=? AND event='calendar_reconnect_needed'",
                      (business_id,)).fetchone():
            return False
        db.execute("INSERT INTO log(business_id,event,detail,created_at) VALUES (?,'calendar_reconnect_needed','',?)",
                   (business_id, now()))
        owner = db.execute(
            "SELECT email FROM users WHERE business_id=? AND role='owner' ORDER BY created_at,id LIMIT 1",
            (business_id,)).fetchone()
    if not owner:
        return False
    url = settings.base_url.rstrip('/') + '/app/settings'
    body = 'Evorove can no longer check your Google Calendar.\n\nOpen Settings and connect it again:\n' + url + '\n'
    try:
        return system_email(settings, owner['email'], 'Reconnect your calendar', body)
    except Exception:
        with connect(settings.db_path) as db:
            db.execute(
                "INSERT INTO log(business_id,event,detail,created_at) VALUES (?,'calendar_reconnect_mail_failed','System SMTP delivery failed',?)",
                (business_id, now()))
        return False


def meeting_booked(settings, business, person, meeting, *, send=None):
    """One note to the owner when a meeting is booked, if they asked to be emailed."""
    if not int((business or {}).get('widget_notify') or 0):
        return False
    with connect(settings.db_path) as db:
        row = db.execute(
            "SELECT email FROM users WHERE business_id=? AND role='owner' ORDER BY created_at LIMIT 1",
            (business['id'],)).fetchone()
    if not row:
        return False
    from .board import format_meeting_start
    from .people_card import shown_email
    when = format_meeting_start(
        (meeting or {}).get('starts_at'),
        (meeting or {}).get('timezone') or business.get('calendar_timezone'))
    who = (person.get('name') or '').strip()
    if who == 'Website visitor':
        who = ''
    who = who or shown_email(person.get('email')) or 'A website visitor'
    how = ' '.join(part for part in (
        (person.get('preferred_contact') or '').strip(),
        (person.get('contact_value') or person.get('phone') or '').strip(),
    ) if part) or shown_email(person.get('email')) or 'the contact on the card'
    url = settings.base_url.rstrip('/') + '/app?person=' + person['id']
    body = who + ' is booked for ' + (when or 'a new time') + '.\nReach them: ' + how + '\nCard: ' + url + '\n'
    try:
        return (send or system_email)(settings, row[0], 'Meeting booked', body)
    except Exception:
        return False


def new_chat(settings, business, person, *, send=None):
    """Tell the owner a visitor started a website chat. Never include message text."""
    if not int(business.get('widget_notify') or 0):
        return False
    with connect(settings.db_path) as db:
        row = db.execute("SELECT email FROM users WHERE business_id=? AND role='owner' ORDER BY created_at LIMIT 1",
                         (business['id'],)).fetchone()
    if not row:
        return False
    from .people_card import shown_email
    visitor = shown_email(person.get('email')) or 'A website visitor'
    url = settings.base_url.rstrip('/') + '/app?person=' + person['id']
    body = visitor + ' started a chat on your website.\nOpen the card: ' + url + '\n'
    return (send or system_email)(settings, row[0], 'New chat on your website', body)


def chat_reply_failed(settings, business, person, *, send=None):
    """One owner notice that live chat could not answer. No message text."""
    with connect(settings.db_path) as db:
        if db.execute("SELECT 1 FROM log WHERE business_id=? AND person_id=? AND event='chat_reply_failed'",
                      (business['id'], person['id'])).fetchone():
            return False
        db.execute("INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)",
                   (business['id'], person['id'], 'chat_reply_failed', 'model', now()))
        row = db.execute("SELECT email FROM users WHERE business_id=? AND role='owner' ORDER BY created_at LIMIT 1",
                         (business['id'],)).fetchone()
    if not row:
        return False
    url = settings.base_url.rstrip('/') + '/app?person=' + person['id']
    body = 'A chat reply failed. We will continue by email.\nOpen the card: ' + url + '\n'
    return (send or system_email)(settings, row[0], 'Chat could not reply', body)


def handoff(settings, business, person, analysis, text, *, send=None):
    """A reply the agent will not answer on its own: a short summary -- what
    the customer asked, and the phone/time/deadline/attachment it could read
    out of their own words -- goes to the owner. Always logged, even when
    there is no owner mailbox yet to send it to."""
    from .people_card import shown_email
    summary = extract_summary(text)
    detail = ' | '.join(part for part in (
        'ask: ' + ((analysis or {}).get('question') or (analysis or {}).get('objection') or '')[:160],
        'phone: ' + summary['phone'] if summary['phone'] else '',
        'time: ' + summary['time'] if summary['time'] else '',
        'deadline: ' + summary['deadline'] if summary['deadline'] else '',
        'attachment mentioned' if summary['has_attachment'] else '',
    ) if part)[:500]
    with connect(settings.db_path) as db:
        db.execute('INSERT INTO log(business_id,person_id,event,detail,created_at) VALUES (?,?,?,?,?)',
                   (business['id'], person['id'], 'handoff_needed', detail, now()))
        row = db.execute("SELECT email FROM users WHERE business_id=? AND role='owner' ORDER BY created_at LIMIT 1",
                         (business['id'],)).fetchone()
    if not row:
        return False
    who = (person.get('name') or '').strip() or shown_email(person.get('email')) or 'A contact'
    url = settings.base_url.rstrip('/') + '/app?person=' + person['id']
    lines = ['Needs a person: ' + who, 'Card: ' + url]
    if summary['phone']:
        lines.append('Phone: ' + summary['phone'])
    if summary['time']:
        lines.append('Time: ' + summary['time'])
    if summary['deadline']:
        lines.append('Deadline: ' + summary['deadline'])
    if summary['has_attachment']:
        lines.append('They mention an attachment.')
    body = '\n'.join(lines) + '\n'
    return (send or system_email)(settings, row[0], 'Needs a person', body)


def deliverability_notice(settings, business, text, *, send=None):
    """A mail filter told us (not the lead) that a letter looked like spam.
    This is reputation risk for the owner's own domain, not a lost lead."""
    with connect(settings.db_path) as db:
        row = db.execute("SELECT email FROM users WHERE business_id=? AND role='owner' ORDER BY created_at LIMIT 1",
                         (business['id'],)).fetchone()
    if not row:
        return False
    body = ('A mail filter flagged one of your emails. This can affect delivery to other '
            'recipients too -- it is worth checking your sending reputation.\n')
    return (send or system_email)(settings, row[0], 'A filter flagged your email', body)
