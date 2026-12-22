"""The Contacts tab (/app/base): a compact add row, a collapsed CSV import,
and a shared table of every contact across every stage."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.db import connect
from test_core import client, settings, signup, business, form  # noqa: F401
from test_pricing import activate


def add_contact(settings, bid, *, company='Acme Co', name='Mike Brown', email=None, stage='cold', minutes=0):
    pid = str(uuid4())
    stamp = (datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc) + timedelta(minutes=minutes)).isoformat()
    with connect(settings.db_path) as db:
        db.execute('INSERT INTO people(id,business_id,name,email,company,pain,evidence_quote,source_url,'
                   'stage,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                   (pid, bid, name, email or pid[:8] + '@acme.example', company, 'A real pain',
                    'We reply late', 'owner', stage, stamp, stamp))
    return pid


def test_contacts_page_has_one_compact_add_row_and_a_collapsed_csv_import(client, settings):
    signup(client)
    page = client.get('/app/base').text
    assert page.count('<form method="post" action="/app/base/collect"') == 1
    assert 'placeholder="Email or company website"' in page
    assert '<details class="csv-import"><summary>Import CSV</summary>' in page
    assert 'action="/app/base/manual"' not in page
    assert 'Back to board' not in page


def test_contacts_table_lists_every_stage_sorted_by_status(client, settings):
    signup(client)
    bid = business(settings)['id']
    add_contact(settings, bid, company='Done Co', stage='done', minutes=1)
    add_contact(settings, bid, company='Lead Co', stage='cold', minutes=2)
    add_contact(settings, bid, company='Working Co', stage='in_progress', minutes=3)
    page = client.get('/app/base').text
    assert page.index('Lead Co') < page.index('Working Co') < page.index('Done Co')
    assert 'Leads' in page and 'In progress' in page and 'Done' in page


def test_contacts_table_searches_by_name_or_company(client, settings):
    signup(client)
    bid = business(settings)['id']
    add_contact(settings, bid, company='Bright Bakery', name='Sam Diaz', minutes=2)
    add_contact(settings, bid, company='Other Co', name='Robin Diaz', minutes=1)
    add_contact(settings, bid, company='Unrelated Inc', name='Taylor Fox', minutes=0)
    page = client.get('/app/base?q=diaz').text
    assert 'Bright Bakery' in page and 'Other Co' in page and 'Unrelated Inc' not in page


def test_collect_preview_asks_add_to_contacts_then_adds(client, settings, monkeypatch):
    signup(client)
    activate(settings)
    from app import collect as collect_module

    def fake_collect(site):
        return {'company': 'Found Co', 'industry': '', 'website': site, 'name': 'Jo Found',
                'role': '', 'email': 'jo@found.example', 'source_url': site}

    monkeypatch.setattr(collect_module, 'collect', fake_collect)
    page = form(client, '/app/base', '/app/base/collect', query='found.example').text
    assert 'Add to contacts?' in page
    assert 'value="Found Co"' in page and 'value="jo@found.example"' in page
    confirmed = form(client, '/app/base', '/app/base/collect/confirm', company='Found Co',
                     email='jo@found.example', source_url='https://found.example').text
    assert 'Added: 1' in confirmed and 'Found Co' in confirmed
