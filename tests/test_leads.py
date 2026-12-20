"""The Leads tab on the board (stage 'cold' shown as "Leads") and the full /app/leads page."""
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
    return page.split('<h2><a class="column-link" href="/app/leads">' + title)[1].split('</section>')[0] \
        if title == 'Leads' else page.split('<h2>' + title)[1].split('</section>')[0]


# --- the tab on the board ---------------------------------------------------------------

def test_leads_tab_lists_only_company_names_newest_first(client, settings):
    signup(client)
    bid = business(settings)['id']
    old = add_lead(settings, bid, company='Older Cleaning LLC', minutes=1)
    new = add_lead(settings, bid, company='Newer Packaging Inc', minutes=5)
    add_lead(settings, bid, company='Talking Co', stage='in_progress', minutes=9)
    page = client.get('/app').text
    tab = column(page, 'Leads')
    assert 'Leads <span class="count">2</span>' in page
    assert '>Cold<' not in page and 'Cold <span' not in page
    names = re.findall(r'hx-target="#person-pane">([^<]+)</a></li>', tab)
    assert names == ['Newer Packaging Inc', 'Older Cleaning LLC']
    # Only the name: no contact, role, pain or email in the tab.
    for hidden in ('Mike Brown', 'Owner', 'Slow replies', '@acme.example'):
        assert hidden not in tab
    # Click opens the same person card as before.
    assert f'href="/app?person={new}" hx-get="/app/people/{new}" hx-target="#person-pane"' in tab
    assert 'Talking Co' not in tab and 'Talking Co' in column(page, 'In progress')
    with connect(settings.db_path) as db:
        assert {row[0] for row in db.execute('SELECT stage FROM people WHERE id IN (?,?)', (old, new))} == {'cold'}


def test_leads_tab_falls_back_to_domain_then_email(client, settings):
    signup(client)
    bid = business(settings)['id']
    add_lead(settings, bid, company='', website='https://www.bright.example/contact', minutes=2)
    add_lead(settings, bid, company=None, website='', email='hello@noweb.example', minutes=1)
    tab = column(client.get('/app').text, 'Leads')
    assert re.findall(r'hx-target="#person-pane">([^<]+)</a></li>', tab) == ['bright.example', 'hello@noweb.example']


def test_leads_tab_shows_fifty_and_a_more_link(client, settings):
    signup(client)
    bid = business(settings)['id']
    for number in range(53):
        add_lead(settings, bid, company=f'Company {number:02d}', minutes=number)
    page = client.get('/app').text
    tab = column(page, 'Leads')
    names = re.findall(r'hx-target="#person-pane">([^<]+)</a></li>', tab)
    assert len(names) == 50 and names[0] == 'Company 52' and names[-1] == 'Company 03'
    assert '<a class="lead-more" href="/app/leads">+ 3 more</a>' in tab
    assert 'Leads <span class="count">53</span>' in page


def test_leads_tab_header_links_to_the_full_page_and_columns_still_refresh(client, settings):
    signup(client)
    page = client.get('/app').text
    assert '<a class="column-link" href="/app/leads">Leads <span class="count">0</span></a>' in page
    assert 'No leads yet.' in page and 'lead-more' not in page
    fragment = client.get('/app/columns').text
    assert 'hx-get="/app/columns" hx-trigger="every 15s"' in fragment
    assert 'href="/app/leads">Leads' in fragment
    for title in ('In progress', 'Offer made', 'Done'):
        assert f'<h2>{title} <span class="count">0</span></h2>' in fragment


def test_person_card_and_results_say_leads_not_cold(client, settings):
    signup(client)
    bid = business(settings)['id']
    pid = add_lead(settings, bid)
    card = client.get('/app/people/' + pid).text
    assert '<p class="eyebrow">Leads</p>' in card and '>cold<' not in card
    assert [title for _, title in board.STAGES][0] == 'Leads'
    assert dict(board.STAGES)['cold'] == 'Leads'


# --- /app/leads ---------------------------------------------------------------------------

def test_leads_page_table_columns_and_cells(client, settings):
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
    page = client.get('/app/leads').text
    assert '<h1>Leads <span class="leads-total">4</span></h1>' in page
    assert '<a class="button secondary" href="/app">&larr; Back to board</a>' in page
    headers = re.findall(r'<th scope="col">([^<]+)</th>', page)
    assert headers == ['Company', 'Industry', 'Website', 'Contact person', 'Email']
    rows = re.findall(r'<tr><td>(.*?)</td><td>(.*?)</td><td>(.*?)</td><td>(.*?)</td><td>(.*?)</td></tr>', page)
    assert [re.sub('<[^>]+>', '', row[0]) for row in rows] == ['Sparkle Office Care', 'Only Name Inc',
                                                              'Only Role LLC', 'Nobody Corp']
    first = rows[0]
    assert first[1] == 'Commercial Cleaning Service'
    assert first[2] == ('<a href="https://www.sparkle.example/team" target="_blank" '
                        'rel="noopener noreferrer">sparkle.example</a>')
    assert first[3] == 'Mike Brown, Owner' and first[4] == 'mike@sparkle.example'
    # Industry falls back to the business niche label.
    assert rows[1][1] == 'Janitorial Services'
    assert rows[1][2] == '<a href="https://only.example" target="_blank" rel="noopener noreferrer">only.example</a>'
    assert rows[1][3] == 'Ana Lee' and rows[2][3] == 'Founder' and rows[3][3] == ''
    assert rows[2][2] == '' and 'javascript:' not in page
    assert 'In Talks' not in page
    # Company opens the person card; nothing else in the row is a link except the website.
    assert re.search(r'<td><a href="/app\?person=[^"]+">Sparkle Office Care</a></td>', page)
    for cell in (first[1], first[3], first[4]):
        assert '<a ' not in cell


def test_leads_page_industry_is_empty_without_niche_or_source(client, settings):
    signup(client)
    add_lead(settings, business(settings)['id'], industry=None)
    row = re.findall(r'<tr><td>(.*?)</td><td>(.*?)</td>', client.get('/app/leads').text)[0]
    assert row[1] == ''


def test_leads_page_paginates_by_one_hundred(client, settings):
    signup(client)
    bid = business(settings)['id']
    for number in range(205):
        add_lead(settings, bid, company=f'Lead {number:03d}', minutes=number)
    first = client.get('/app/leads').text
    assert first.count('<tr><td>') == 100 and 'Lead 204' in first and 'Lead 105' in first
    assert 'Page 1 of 3' in first and 'href="/app/leads?page=2" rel="next">Next</a>' in first
    assert '<span class="pager-off" aria-disabled="true">Previous</span>' in first
    second = client.get('/app/leads?page=2').text
    assert 'Page 2 of 3' in second and 'Lead 104' in second and 'Lead 005' in second
    assert 'href="/app/leads?page=1" rel="prev">Previous</a>' in second
    last = client.get('/app/leads?page=3').text
    assert last.count('<tr><td>') == 5 and 'Lead 000' in last
    assert '<span class="pager-off" aria-disabled="true">Next</span>' in last
    for bad in ('0', '-1', '4', 'abc', '2.5', ''):
        assert 'Page 1 of 3' in client.get('/app/leads?page=' + bad).text, bad


def test_leads_page_empty_state(client):
    signup(client)
    page = client.get('/app/leads').text
    assert 'No leads yet.' in page and '<table' not in page and 'Page 1 of' not in page


def test_leads_page_requires_login_and_shows_only_own_business(client, settings):
    response = client.get('/app/leads')
    assert response.status_code in {303, 401} or 'login' in response.headers.get('location', '')
    signup(client)
    auth.signup(settings, 'second@example.com', 'another password', 'Second')
    with connect(settings.db_path) as db:
        other = db.execute('SELECT id FROM businesses WHERE id!=?', (business(settings)['id'],)).fetchone()[0]
    add_lead(settings, other, company='Someone Else Ltd')
    assert 'Someone Else Ltd' not in client.get('/app/leads').text
    assert 'Someone Else Ltd' not in client.get('/app').text


def test_industry_column_exists():
    from pathlib import Path
    assert (Path(__file__).parents[1] / 'migrations' / '021_people_industry.sql').read_text().strip() == \
        'ALTER TABLE people ADD COLUMN industry TEXT;'
