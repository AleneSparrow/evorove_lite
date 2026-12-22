"""Stage 5.8 (board popover) and 5.10 (Conversations tab): read-only inbox
view, no reply-from-cabinet. No LLM involved anywhere in this file."""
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


# --- board: the conversation filler panel is gone, the popover leads to Conversations -----

def test_board_has_no_leftover_conversation_panel(client, settings):
    signup(client)
    activate(settings)
    page = client.get('/app').text
    assert 'THE CONVERSATION' not in page
    assert 'Every move is visible' not in page
    assert 'Select a person to read the evidence' not in page
    assert 'person-pane' not in page


def test_board_popover_shows_company_contact_email_status_and_a_conversation_link(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        add_person(db, bid, 'p1', email='alice@example.com', stage='in_progress')
    page = client.get('/app').text
    assert 'popovertarget="pop-p1"' in page
    assert 'id="pop-p1" popover' in page
    assert 'Acme Dental' in page and 'Alice' in page and 'alice@example.com' in page
    assert '<p class="eyebrow">In progress</p>' in page
    assert 'href="/app/conversations/p1">Go to conversation</a>' in page


def test_board_popover_conversation_link_opens_that_persons_dialogue(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        add_person(db, bid, 'p1', company='Acme Dental')
        add_message(db, 'p1', 'm1', 'out', 'Hello there', ago(2), seen_at=ago(2))
    page = client.get('/app').text
    link = page.split('href="/app/conversations/p1">Go to conversation</a>')[0]
    assert link  # the link is really on the page
    opened = client.get('/app/conversations/p1').text
    assert 'Acme Dental' in opened and 'Hello there' in opened


# --- the Conversations tab (nav) -----------------------------------------------------------

def test_nav_has_one_conversations_tab_right_after_contacts(client, settings):
    signup(client)
    page = client.get('/app').text
    nav = page.split('<nav aria-label="App">')[1].split('</nav>')[0]
    assert nav.count('Conversations') == 1
    assert 'Messages' not in nav
    assert nav.index('>Contacts<') < nav.index('>Conversations<') < nav.index('>Results<')


def test_nav_conversations_badge_reflects_unread_count(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    assert '>Conversations</a>' in client.get('/app').text
    with connect(settings.db_path) as db:
        add_person(db, bid, 'p1')
        add_message(db, 'p1', 'm1', 'in', 'Hello', ago(1))
    assert '>Conversations<span class="nav-badge">1</span></a>' in client.get('/app').text


# --- the list pane ---------------------------------------------------------------------------

def test_conversations_empty_state(client, settings):
    signup(client)
    activate(settings)
    assert 'No conversations yet. They appear here once the agent writes to a lead.' in \
        client.get('/app/conversations').text


def test_conversations_search_filters_by_company_or_contact(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        add_person(db, bid, 'p1', company='Acme Dental', name='Alice')
        add_person(db, bid, 'p2', company='Brightwell Law', name='Bob')
        add_message(db, 'p1', 'm1', 'out', 'Hi', ago(1), seen_at=ago(1))
        add_message(db, 'p2', 'm2', 'out', 'Hi', ago(1), seen_at=ago(1))
    page = client.get('/app/conversations', params={'q': 'brightwell'}).text
    assert 'Brightwell Law' in page and 'Acme Dental' not in page


def test_conversations_list_sorts_by_last_opened_dialogue(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        add_person(db, bid, 'older', company='Older Co')
        add_person(db, bid, 'newer', company='Newer Co')
        add_message(db, 'older', 'm1', 'out', 'Hello there', ago(10), seen_at=ago(10))
        add_message(db, 'newer', 'm2', 'out', 'A fresh note', ago(1), seen_at=ago(1))
    # Before anything is opened, the list falls back to last message activity.
    page = client.get('/app/conversations').text
    assert page.index('Newer Co') < page.index('Older Co')
    # Opening the older dialogue brings it to the top, even though its message is stale.
    client.get('/app/conversations/older')
    page = client.get('/app/conversations').text
    assert page.index('Older Co') < page.index('Newer Co')


def test_conversations_unread_badge_in_list(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        add_person(db, bid, 'p1')
        add_message(db, 'p1', 'm1', 'in', 'A fresh reply', ago(1))  # unseen
    page = client.get('/app/conversations').text
    assert 'unread-dot' in page and 'class="dialogue-row unread' in page


# --- the thread pane ---------------------------------------------------------------------------

def test_conversations_thread_strips_footer_shows_subject_once_and_marks_seen(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        add_person(db, bid, 'p1')
        add_message(db, 'p1', 'm1', 'out', 'Our first letter'
                    '\n\n--\nAcme\n123 Main St\nUnsubscribe: https://x.example/u/1\n',
                    ago(3), seen_at=ago(3), subject='A quick question')
        add_message(db, 'p1', 'm2', 'in', 'Sure, tell me more', ago(1))  # unseen
    page = client.get('/app/conversations/p1').text
    assert 'Unsubscribe' not in page
    assert page.count('A quick question') == 1
    assert 'message out' in page and 'message in' in page
    assert client.get('/app/conversations').text.find('unread-dot') == -1  # viewing marked it seen
    with connect(settings.db_path) as db:
        row = db.execute("SELECT seen_at FROM messages WHERE id='m2'").fetchone()
    assert row['seen_at'] is not None


def test_conversations_thread_is_tenant_scoped(client, settings):
    signup(client)
    activate(settings)
    with connect(settings.db_path) as db:
        db.execute('INSERT INTO businesses (id,name,created_at) VALUES (?,?,?)', ('other-biz', 'Other Co', now()))
        add_person(db, 'other-biz', 'p-other')
        add_message(db, 'p-other', 'm1', 'out', 'Hi', ago(1), seen_at=ago(1))
    assert client.get('/app/conversations/p-other').status_code == 404


def test_conversations_clicking_a_message_links_to_it_in_the_mailbox(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        add_person(db, bid, 'has-gmail')
        add_message(db, 'has-gmail', 'm1', 'out', 'First one', ago(2), seen_at=ago(2),
                    gmail_thread_id='thread-abc')
        add_message(db, 'has-gmail', 'm2', 'in', 'Second one', ago(1), gmail_thread_id='thread-abc')
        add_person(db, bid, 'no-link')
        add_message(db, 'no-link', 'm3', 'out', 'Hi', ago(1), seen_at=ago(1))
    with_link = client.get('/app/conversations/has-gmail').text
    assert 'href="https://mail.google.com/mail/u/0/#all/thread-abc"' in with_link
    assert with_link.count('class="message ') == with_link.count(
        'href="https://mail.google.com/mail/u/0/#all/thread-abc"')
    without_link = client.get('/app/conversations/no-link').text
    assert 'mail.google.com' not in without_link


# --- human dates, live search, no stray chrome -------------------------------------------

def test_human_date_today_this_year_and_earlier(settings):
    from app import board
    settings.values['TIMEZONE_OWNER'] = 'America/New_York'
    moment = datetime(2026, 12, 22, 20, 4, tzinfo=timezone.utc)  # 15:04 Eastern
    assert board.human_date(moment.isoformat(), settings, moment) == '15:04'
    earlier_today = datetime(2026, 12, 22, 13, 2, tzinfo=timezone.utc).isoformat()  # 08:02 Eastern
    assert board.human_date(earlier_today, settings, moment) == '08:02'
    this_year = datetime(2026, 3, 5, 17, 0, tzinfo=timezone.utc).isoformat()
    assert board.human_date(this_year, settings, moment) == 'Mar 5, 12:00'
    earlier_year = datetime(2025, 12, 22, 17, 0, tzinfo=timezone.utc).isoformat()
    assert board.human_date(earlier_year, settings, moment) == 'Dec 22, 2025'


def test_conversations_dates_are_human_not_raw_iso(client, settings):
    signup(client)
    activate(settings)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        add_person(db, bid, 'p1')
        add_message(db, 'p1', 'm1', 'out', 'Hello there', '2024-01-05T09:30:00+00:00', seen_at=ago(1))
    page = client.get('/app/conversations').text
    assert '2024-01-05T09:30:00' not in page and 'Jan 5, 2024' in page
    thread = client.get('/app/conversations/p1').text
    assert '2024-01-05T09:30:00' not in thread and 'Jan 5, 2024' in thread


def test_conversations_search_is_live_and_has_no_stray_chrome(client, settings):
    signup(client)
    activate(settings)
    page = client.get('/app/conversations').text
    assert 'hx-trigger="keyup changed delay:250ms, search"' in page
    assert 'hx-target="#dialogue-list"' in page and 'hx-select="#dialogue-list"' in page
    assert 'Back to board' not in page
    assert 'Every reply, in one place' not in page
    assert '<button>Search</button>' not in page
    assert 'placeholder="Search by name or company"' in page
