"""Owner notifications; errors never include provider URLs or exception text."""
import os
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from fastapi import HTTPException

from .db import connect, now


def telegram(settings, text):
    token, chat = settings.get('TELEGRAM_BOT_TOKEN'), settings.get('TELEGRAM_CHAT_ID')
    if not token or not chat:
        return False
    try:
        response = httpx.post(f'https://api.telegram.org/bot{token}/sendMessage',
                              json={'chat_id': chat, 'text': text[:4000]}, timeout=15)
        response.raise_for_status()
        if not response.json().get('ok'):
            raise ValueError()
        return True
    except Exception:
        with connect(settings.db_path) as db:
            db.execute("INSERT INTO log(event,detail,created_at) VALUES ('telegram_failed','Notification delivery failed',?)", (now(),))
        return False


def failure_alert(settings, business_id, kind, error_type):
    return telegram(settings, f'Evorove job failed: {kind}\nBusiness: {business_id or "system"}\nError: {error_type}')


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


def daily_summary(settings, current=None):
    current = current or datetime.now(timezone.utc)
    since = (current - timedelta(hours=24)).isoformat()
    with connect(settings.db_path) as db:
        businesses = db.execute('SELECT id,name FROM businesses ORDER BY created_at').fetchall()
        system_errors = db.execute("SELECT count(*) FROM log WHERE business_id IS NULL AND created_at>=? AND (event LIKE '%failed' OR event='error')", (since,)).fetchone()[0]
        parts = ['Evorove — last 24 hours', f'System errors: {system_errors}']
        for business in businesses:
            bid = business['id']
            last = db.execute("SELECT status,found FROM runs WHERE business_id=? AND kind='search' ORDER BY started_at DESC,id DESC LIMIT 1", (bid,)).fetchone()
            counts = {}
            for direction, label in (('out', 'Letters'), ('in', 'Replies')):
                counts[label] = db.execute('SELECT count(*) FROM messages m JOIN people p ON p.id=m.person_id WHERE p.business_id=? AND m.direction=? AND m.created_at>=?', (bid, direction, since)).fetchone()[0]
            counts['Offers'] = db.execute("SELECT count(*) FROM messages m JOIN people p ON p.id=m.person_id WHERE p.business_id=? AND m.direction='out' AND lower(m.move)='offer' AND m.created_at>=?", (bid, since)).fetchone()[0]
            counts['Payments'] = db.execute('SELECT count(*) FROM payments WHERE business_id=? AND test_mode=0 AND created_at>=?', (bid, since)).fetchone()[0]
            counts['Errors'] = db.execute("SELECT count(*) FROM runs WHERE business_id=? AND status='failed' AND started_at>=?", (bid, since)).fetchone()[0]
            counts['Errors'] += db.execute("SELECT count(*) FROM log WHERE business_id=? AND created_at>=? AND (event LIKE '%failed' OR event='error')", (bid, since)).fetchone()[0]
            parts.append(f'{business["name"]}: Search {last["status"] + ", found " + str(last["found"]) if last else "not run"}; ' + '; '.join(f'{key}: {value}' for key, value in counts.items()))
    # Deliver all businesses without silently truncating the tail of a large account.
    delivered = True
    chunk = ''
    for part in parts:
        if len(chunk) + len(part) > 3900:
            delivered = telegram(settings, chunk) and delivered
            chunk = ''
        chunk += part + '\n'
    return telegram(settings, chunk) and delivered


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
    try:
        url = billing.portal(settings, dict(owner))
    except HTTPException:
        url = settings.base_url + '/app/billing'
    system_email(settings, owner['email'], 'Your trial ends tomorrow',
                 'Your trial ends tomorrow.\n\nManage your subscription:\n' + url + '\n')
    with connect(settings.db_path) as db:
        if db.execute("SELECT 1 FROM log WHERE business_id=? AND event='trial_ending_notice' AND detail=?",
                      (business['id'], detail)).fetchone():
            return True
        db.execute("INSERT INTO log(business_id,event,detail,created_at) VALUES (?,'trial_ending_notice',?,?)",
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
