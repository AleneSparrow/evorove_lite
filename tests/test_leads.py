"""The CRM board: every stage shown as a compact company list, and each
stage's own full-screen table at /app/stage/<stage> (sortable, searchable,
paginated)."""
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app import auth, board
from app.db import connect, now
from test_core import client, settings, signup, form, business  # noqa: F401

START = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def add_lead(settings, bid, *, company='Acme Co', website='https://www.acme.example/about', email=None,
             name='Mike Brown', role='Owner', industry=None, stage='cold', minutes=0):
    pid = str(uuid4())
    stamp = (START + timedelta(minutes=minutes)).isoformat()
    with connect(settings.db_path) as db:
        db.execute('INSERT INTO people(id,business_id,name,email,company,website,role,industry,pain,'
                   'evidence_quote,source_url,stage,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (pid, bid, name, email or pid[:8] + '@acme.example', company, website, role, industry,
                    'Slow replies', 'We reply late', 'https://acme.example/team', stage, stamp, stamp))
    return pid


def column(page, title):
    return page.split('<h2>')[1:][[t for _, t in board.STAGES].index(title)].split('</section>')[0]


# --- the board: a compact list for every stage ----------------------------------------------

def test_board_lists_company_and_contact_newest_first_for_every_stage(client, settings):
    signup(client)
    bid = business(settings)['id']
    old = add_lead(settings, bid, company='Older Cleaning LLC', stage='in_progress', minutes=1)
    new = add_lead(settings, bid, company='Newer Packaging Inc', stage='in_progress', minutes=5)
    add_lead(settings, bid, company='Talking Co', stage='done', minutes=9)
    page = client.get('/app').text
    tab = column(page, 'In progress')
    assert 'In progress <span class="count">2</span>' in page
    names = re.findall(r'<strong>([^<]+)</strong>', tab)
    assert names == ['Newer Packaging Inc', 'Older Cleaning LLC']
    assert 'person-contact"> · Mike Brown' in tab
    # No big card deck, no board-side conversation panel.
    assert 'person-pane' not in page
    assert f'popovertarget="pop-{new}"' in tab
    assert 'Talking Co' not in tab and 'Talking Co' in column(page, 'Done')
    with connect(settings.db_path) as db:
        assert {row[0] for row in db.execute('SELECT stage FROM people WHERE id IN (?,?)', (old, new))} == {'in_progress'}


def test_board_popover_shows_where_the_lead_came_from(client, settings):
    """2026-12 cabinet redesign: board._card still computes source_label
    (Parser / Added manually / Website chat / Found by search) but
    columns.html stopped rendering it -- a lead's popover showed no source
    at all. add_lead's own source_url counts as 'Found by search'."""
    signup(client)
    bid = business(settings)['id']
    add_lead(settings, bid, company='Search Co', stage='in_progress', minutes=1)
    add_lead(settings, bid, company='Chat Co', stage='in_progress', minutes=2)
    with connect(settings.db_path) as db:
        db.execute("UPDATE people SET source_url='website-chat' WHERE company='Chat Co'")
    tab = column(client.get('/app').text, 'In progress')
    assert 'Website chat' in tab
    assert 'Found by search' in tab


def test_board_falls_back_to_domain_then_email(client, settings):
    signup(client)
    bid = business(settings)['id']
    add_lead(settings, bid, company='', website='https://www.bright.example/contact', minutes=2)
    add_lead(settings, bid, company=None, website='', email='hello@noweb.example', minutes=1)
    tab = column(client.get('/app').text, 'Leads')
    assert re.findall(r'<strong>([^<]+)</strong>', tab) == ['bright.example', 'hello@noweb.example']


def test_board_caps_at_fifty_with_a_more_link(client, settings):
    signup(client)
    bid = business(settings)['id']
    for number in range(53):
        add_lead(settings, bid, company=f'Company {number:02d}', stage='done', minutes=number)
    page = client.get('/app').text
    tab = column(page, 'Done')
    names = re.findall(r'<strong>([^<]+)</strong>', tab)
    assert len(names) == 50 and names[0] == 'Company 52' and names[-1] == 'Company 03'
    assert '<a class="lead-more" href="/app/stage/done">+ 3 more</a>' in tab
    assert 'Done <span class="count">53</span>' in page


def test_board_header_links_to_the_stage_table_and_columns_still_refresh(client, settings):
    signup(client)
    page = client.get('/app').text
    assert '<a class="column-link" href="/app/stage/cold">Leads <span class="count">0</span></a>' in page
    assert 'No people here yet.' in page and 'lead-more' not in page
    fragment = client.get('/app/columns').text
    assert 'hx-get="/app/columns" hx-trigger="every 15s"' in fragment
    assert 'href="/app/stage/cold">Leads' in fragment
    for stage, title in board.STAGES:
        if stage != 'cold':
            assert f'href="/app/stage/{stage}">{title} <span class="count">0</span></a>' in fragment


def test_person_card_and_results_say_leads_not_cold(client, settings):
    signup(client)
    bid = business(settings)['id']
    pid = add_lead(settings, bid)
    card = client.get('/app/people/' + pid).text
    assert '<p class="eyebrow">Leads</p>' in card and '>cold<' not in card
    assert [title for _, title in board.STAGES][0] == 'Leads'
    assert dict(board.STAGES)['cold'] == 'Leads'


# --- /app/stage/<stage> ------------------------------------------------------------------

def test_stage_table_columns_and_cells(client, settings):
    signup(client)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET niche='561720'")  # Janitorial Services
    add_lead(settings, bid, company='Sparkle Office Care', website='https://www.sparkle.example/team',
             email='mike@sparkle.example', industry='Commercial Cleaning Service', minutes=3)
    add_lead(settings, bid, company='Only Name Inc', website='only.example', name='Ana Lee', role='',
             email='ana@only.example', minutes=2)
    add_lead(settings, bid, company='Only Role LLC', website=None, name='', role='Founder', minutes=1)
    add_lead(settings, bid, company='Nobody Corp', website='javascript:alert(1)', name=None, role=None, minutes=0)
    add_lead(settings, bid, company='In Talks', stage='offer_made', minutes=9)
    page = client.get('/app/stage/cold').text
    assert '<h1>Leads <span class="leads-total">4</span></h1>' in page
    assert '<a class="table-close" href="/app" aria-label="Close">&times;</a>' in page
    headers = [h.split(' \u2193')[0].split(' \u2191')[0] for h in re.findall(r'<th scope="col"><a[^>]*>([^<]+)', page)]
    assert headers == ['Company', 'Industry', 'Website', 'Contact person', 'Email', 'Phone', 'Stage', 'Last action']
    companies = re.findall(r'<button type="button" class="person-link"[^>]*>([^<]*)</button>', page)
    assert companies == ['Sparkle Office Care', 'Only Name Inc', 'Only Role LLC', 'Nobody Corp']
    assert 'Commercial Cleaning Service' in page
    assert ('<a href="https://www.sparkle.example/team" target="_blank" '
           'rel="noopener noreferrer">sparkle.example</a>') in page
    # Name on its own (nowrap) line, role on a second, muted line.
    assert '<td class="contact-cell"><span class="contact-name">Mike Brown</span><span class="contact-role">Owner</span></td>' in page
    assert '<td class="contact-cell"><span class="contact-name">Ana Lee</span></td>' in page
    assert '<td class="contact-cell"><span class="contact-role">Founder</span></td>' in page
    assert '<td class="contact-cell"></td>' in page
    # Industry falls back to the business niche label.
    assert 'Janitorial Services' in page
    assert '<a href="https://only.example" target="_blank" rel="noopener noreferrer">only.example</a>' in page
    assert 'javascript:' not in page
    assert 'In Talks' not in page


def test_stage_table_industry_is_empty_without_niche_or_source(client, settings):
    signup(client)
    add_lead(settings, business(settings)['id'], industry=None)
    page = client.get('/app/stage/cold').text
    row = re.search(r'<tbody>(.*?)</tbody>', page, re.S)[1]
    assert '<td></td>' in row


def test_stage_table_sorts_by_column(client, settings):
    signup(client)
    bid = business(settings)['id']
    add_lead(settings, bid, company='Beta Co', minutes=1)
    add_lead(settings, bid, company='Alpha Co', minutes=2)
    asc = client.get('/app/stage/cold?sort=company&direction=asc').text
    assert asc.index('Alpha Co') < asc.index('Beta Co')
    desc = client.get('/app/stage/cold?sort=company&direction=desc').text
    assert desc.index('Beta Co') < desc.index('Alpha Co')


def test_stage_table_searches_by_name_or_company(client, settings):
    signup(client)
    bid = business(settings)['id']
    add_lead(settings, bid, company='Bright Bakery', name='Sam Diaz', minutes=2)
    add_lead(settings, bid, company='Other Co', name='Robin Diaz', minutes=1)
    add_lead(settings, bid, company='Unrelated Inc', name='Taylor Fox', minutes=0)
    page = client.get('/app/stage/cold?q=diaz').text
    assert 'Bright Bakery' in page and 'Other Co' in page and 'Unrelated Inc' not in page
    assert 'Clear</a>' in page


def test_stage_table_paginates_by_one_hundred(client, settings):
    signup(client)
    bid = business(settings)['id']
    for number in range(205):
        add_lead(settings, bid, company=f'Lead {number:03d}', minutes=number)
    first = client.get('/app/stage/cold').text
    assert first.count('class="person-link"') == 100 and 'Lead 204' in first and 'Lead 105' in first
    assert 'Page 1 of 3' in first and 'rel="next">Next</a>' in first
    assert '<span class="pager-off" aria-disabled="true">Previous</span>' in first
    second = client.get('/app/stage/cold?page=2').text
    assert 'Page 2 of 3' in second and 'Lead 104' in second and 'Lead 005' in second
    last = client.get('/app/stage/cold?page=3').text
    assert last.count('class="person-link"') == 5 and 'Lead 000' in last
    assert '<span class="pager-off" aria-disabled="true">Next</span>' in last
    for bad in ('0', '-1', '4', 'abc', '2.5', ''):
        assert 'Page 1 of 3' in client.get('/app/stage/cold?page=' + bad).text, bad


def test_stage_table_empty_state(client):
    signup(client)
    page = client.get('/app/stage/cold').text
    assert 'No one here yet.' in page and '<table' not in page and 'Page 1 of' not in page


def test_stage_table_rejects_an_unknown_stage(client):
    signup(client)
    assert client.get('/app/stage/bogus').status_code == 404


def test_stage_table_requires_login_and_shows_only_own_business(client, settings):
    response = client.get('/app/stage/cold')
    assert response.status_code in {303, 401} or 'login' in response.headers.get('location', '')
    signup(client)
    auth.signup(settings, 'second@example.com', 'another password', 'Second')
    with connect(settings.db_path) as db:
        other = db.execute('SELECT id FROM businesses WHERE id!=?', (business(settings)['id'],)).fetchone()[0]
    add_lead(settings, other, company='Someone Else Ltd')
    assert 'Someone Else Ltd' not in client.get('/app/stage/cold').text
    assert 'Someone Else Ltd' not in client.get('/app').text


def test_industry_column_exists():
    from pathlib import Path
    assert (Path(__file__).parents[1] / 'migrations' / '021_people_industry.sql').read_text().strip() == \
        'ALTER TABLE people ADD COLUMN industry TEXT;'
