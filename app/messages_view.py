"""Stage 5.10: the owner's unified Conversations tab across every person --
read-only, no reply-from-cabinet here. Quoted replies are already stripped
before a message is stored (see outreach.reply_text); the CAN-SPAM footer
outreach.deliver appends to an outgoing body is stripped here, for
display only."""
from urllib.parse import quote

from fastapi import HTTPException

from . import board, people_card
from .db import connect, now

FOOTER_START = '\n\n--\n'
PREVIEW_LEN = 140


def strip_footer(body):
    return (body or '').split(FOOTER_START, 1)[0].rstrip()


def _label(row):
    return ((row['company'] or '').strip() or board.site_domain(row['website'])
            or (row['name'] or '').strip() or people_card.shown_email(row['email']) or 'Unknown')


def dialogues(settings, business_id, query='', moment=None):
    """List of every person who has at least one message, most-recently-opened dialogue
    first; a dialogue never opened yet sorts by its last message instead."""
    with connect(settings.db_path) as db:
        rows = db.execute(
            "SELECT p.id,p.company,p.name,p.email,p.website,"
            " (SELECT body FROM messages WHERE person_id=p.id ORDER BY created_at DESC,id DESC LIMIT 1) AS last_body,"
            " (SELECT created_at FROM messages WHERE person_id=p.id ORDER BY created_at DESC,id DESC LIMIT 1) AS last_at,"
            " (SELECT count(*) FROM messages WHERE person_id=p.id AND direction='in' AND seen_at IS NULL) AS unread"
            " FROM people p WHERE p.business_id=?"
            " AND EXISTS (SELECT 1 FROM messages WHERE person_id=p.id)"
            " ORDER BY COALESCE(p.messages_opened_at, last_at) DESC", (business_id,)).fetchall()
    needle = (query or '').strip().casefold()
    out = []
    for row in rows:
        label = _label(row)
        if needle and needle not in label.casefold() and needle not in (row['name'] or '').casefold():
            continue
        preview = strip_footer(row['last_body']).strip().replace('\n', ' ')
        out.append({
            'id': row['id'], 'company': label, 'contact': (row['name'] or '').strip(),
            'preview': preview[:PREVIEW_LEN], 'last_at': board.human_date(row['last_at'], settings, moment),
            'unread': bool(row['unread']),
        })
    return out


def unread_count(settings, business_id):
    with connect(settings.db_path) as db:
        row = db.execute(
            "SELECT count(*) FROM messages m JOIN people p ON p.id=m.person_id"
            " WHERE p.business_id=? AND m.direction='in' AND m.seen_at IS NULL", (business_id,)).fetchone()
    return row[0]


def _gmail_url(thread_id):
    return 'https://mail.google.com/mail/u/0/#all/' + quote(thread_id)


def _mailbox_url(messages):
    """Gmail (its thread id) first, else a stored Outlook webLink -- either
    works from any message in the thread, since they share one conversation.
    None for IMAP/SMTP or a thread with no id yet: the caller shows a hint
    instead of a link."""
    for message in messages:
        if message.get('gmail_thread_id'):
            return _gmail_url(message['gmail_thread_id'])
    for message in messages:
        if message.get('web_link'):
            return message['web_link']
    return None


def _message_url(message, fallback):
    """The letter this one message lives in, in the owner's mailbox -- its own
    link if it has one, else whatever link the rest of the thread offers."""
    if message.get('gmail_thread_id'):
        return _gmail_url(message['gmail_thread_id'])
    if message.get('web_link'):
        return message['web_link']
    return fallback


def thread(settings, business_id, person_id, moment=None):
    """Also records this as the dialogue's most recent open, for dialogues() to sort by,
    and marks its inbound messages seen."""
    with connect(settings.db_path) as db:
        person = db.execute('SELECT * FROM people WHERE business_id=? AND id=?',
                            (business_id, person_id)).fetchone()
        if not person:
            raise HTTPException(404, 'Person not found')
        rows = [dict(item) for item in db.execute(
            'SELECT * FROM messages WHERE person_id=? ORDER BY created_at,id', (person_id,))]
        db.execute("UPDATE messages SET seen_at=? WHERE person_id=? AND direction='in' AND seen_at IS NULL",
                   (now(), person_id))
        db.execute('UPDATE people SET messages_opened_at=? WHERE id=?', (now(), person_id))
    mailbox_url = _mailbox_url(rows)
    messages = [{**row, 'body': strip_footer(row['body']), 'mailbox_url': _message_url(row, mailbox_url),
                'created_at': board.human_date(row['created_at'], settings, moment)} for row in rows]
    return {
        'person': {'id': person['id'], 'company': _label(person), 'name': person['name'],
                   'email': people_card.shown_email(person['email'])},
        'messages': messages,
        'mailbox_url': mailbox_url,
    }
