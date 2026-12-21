"""Stage 5.8 (board popover) and 5.9 (Messages tab): read-only inbox view,
no reply-from-cabinet. No LLM involved anywhere in this file."""
from datetime import datetime, timedelta, timezone

from app.db import connect, now
from test_core import client, settings, signup, business
from test_pricing import activate

CURRENT = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def ago(hours):
    return (CURRENT - timedelta(hours=hours)).isoformat()


def add_person(db, bid, person_id, *, company='Acme Dental', name='Alice', email=None,
               stage='in_progress'):
    email = email or (person_id + '@example.com')
    db.execute(
        'INSERT INTO people (id,business_id,name,email,company,role,pain,evidence_quote,source_url,'
        'stage,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
        (person_id, bid, name, email, company, 'Owner', 'A real pain', 'A real quote',
         'owner', stage, ago(5), ago(5)))


def add_message(db, person_id, message_id, direction, body, created, *, seen_at=None,
                gmail_thread_id=None, web_link=None, subject=None):
    db.execute(
        'INSERT INTO messages (id,person_id,direction,subject,body,created_at,seen_at,gmail_thread_id,web_link) '
        'VALUES (?,?,?,?,?,?,?,?,?)',
        (message_id, person_id, direction, subject, body, created, seen_at, gmail_thread_id, web_link))


def test_board_popover_shows_company_contact_email_status_and_links(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        add_person(db, bid, 'p1', email='alice@example.com', stage='in_progress')
    page = client.get('/app').text
    assert 'popovertarget="pop-p1"' in page
    assert 'id="pop-p1" popover' in page
    assert 'Acme Dental' in page and 'Alice' in page and 'alice@example.com' in page
    assert '>In progress</span>' in page
    assert 'href="/app/messages/p1">Open conversation</a>' in page
    assert 'hx-get="/app/people/p1" hx-target="#person-pane" popovertarget="pop-p1"' in page


def test_messages_list_orders_by_last_activity_and_flags_unread(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        add_person(db, bid, 'older', company='Older Co')
        add_person(db, bid, 'newer', company='Newer Co')
        add_message(db, 'older', 'm1', 'out', 'Hello there', ago(10), seen_at=ago(10))
        add_message(db, 'newer', 'm2', 'in', 'A fresh reply', ago(1))  # unseen
    page = client.get('/app/messages').text
    assert page.index('Newer Co') < page.index('Older Co')
    assert 'badge-new' in page and 'New reply' in page


def test_messages_search_filters_by_company_or_contact(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        add_person(db, bid, 'p1', company='Acme Dental', name='Alice')
        add_person(db, bid, 'p2', company='Brightwell Law', name='Bob')
        add_message(db, 'p1', 'm1', 'out', 'Hi', ago(1), seen_at=ago(1))
        add_message(db, 'p2', 'm2', 'out', 'Hi', ago(1), seen_at=ago(1))
    page = client.get('/app/messages', params={'q': 'brightwell'}).text
    assert 'Brightwell Law' in page and 'Acme Dental' not in page


def test_messages_empty_state(client, settings):
    signup(client)
    activate(settings)
    assert 'No conversations yet.' in client.get('/app/messages').text


def test_messages_thread_strips_footer_shows_subject_once_and_marks_seen(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        add_person(db, bid, 'p1')
        add_message(db, 'p1', 'm1', 'out', 'Our first letter'
                    '\n\n--\nAcme\n123 Main St\nUnsubscribe: https://x.example/u/1\n',
                    ago(3), seen_at=ago(3), subject='A quick question')
        add_message(db, 'p1', 'm2', 'in', 'Sure, tell me more', ago(1))  # unseen
    page = client.get('/app/messages/p1').text
    assert 'Unsubscribe' not in page
    assert page.count('A quick question') == 1
    assert '<article class="message out">' in page and '<article class="message in">' in page
    assert client.get('/app/messages').text.find('badge-new') == -1  # viewing marked it seen
    with connect(settings.db_path) as db:
        row = db.execute("SELECT seen_at FROM messages WHERE id='m2'").fetchone()
    assert row['seen_at'] is not None


def test_messages_thread_is_tenant_scoped(client, settings):
    signup(client)
    activate(settings)
    with connect(settings.db_path) as db:
        db.execute('INSERT INTO businesses (id,name,created_at) VALUES (?,?,?)', ('other-biz', 'Other Co', now()))
        add_person(db, 'other-biz', 'p-other')
        add_message(db, 'p-other', 'm1', 'out', 'Hi', ago(1), seen_at=ago(1))
    assert client.get('/app/messages/p-other').status_code == 404


def test_messages_mailbox_link_present_for_gmail_thread_absent_otherwise(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        add_person(db, bid, 'has-gmail')
        add_message(db, 'has-gmail', 'm1', 'out', 'Hi', ago(1), seen_at=ago(1), gmail_thread_id='thread-abc')
        add_person(db, bid, 'no-link')
        add_message(db, 'no-link', 'm2', 'out', 'Hi', ago(1), seen_at=ago(1))
    with_link = client.get('/app/messages/has-gmail').text
    assert 'Open in mailbox' in with_link and 'thread-abc' in with_link
    without_link = client.get('/app/messages/no-link').text
    assert 'Open in mailbox' not in without_link
    assert 'IMAP/SMTP' in without_link


def test_nav_messages_badge_reflects_unread_count(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    assert '>Messages</a>' in client.get('/app').text
    with connect(settings.db_path) as db:
        add_person(db, bid, 'p1')
        add_message(db, 'p1', 'm1', 'in', 'Hello', ago(1))
    assert '>Messages<span class="nav-badge">1</span></a>' in client.get('/app').text
