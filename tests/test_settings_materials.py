"""Step 5 "Your materials" in Settings: upload a file or add a link, the
one-time extraction into company_facts, the owner's edit/delete of a fact,
and the missing-facts list -- end to end through the real routes."""
import pytest

from app.db import connect
from test_core import business, client, enable_ai, form, settings, signup

FAKE_FACTS = {'facts': [
    {'category': 'licenses_insurance', 'question': 'Are you insured?', 'answer': 'We carry $2M general liability insurance.'},
]}


def test_uploading_a_file_extracts_facts_and_lists_them(client, settings, monkeypatch):
    signup(client)
    monkeypatch.setattr('app.llm.ask', lambda *a, **k: FAKE_FACTS)
    page = client.get('/app/settings')
    token = page.text.split('name="csrf" value="')[1].split('"')[0]
    response = client.post('/app/settings/materials/upload', data={'csrf': token},
                           files={'file': ('terms.txt', b'We carry $2M general liability insurance.', 'text/plain')})
    assert response.status_code == 303
    assert response.headers['location'] == '/app/settings?material=added#docs'
    page = client.get('/app/settings').text
    assert 'terms.txt' in page and '1 fact found' in page
    assert 'We carry $2M general liability insurance.' in page
    assert 'Licenses &amp; insurance' in page
    assert 'fact-source">terms.txt<' in page  # the fact's own source tag, not "Added manually"


def test_a_fact_added_by_hand_is_tagged_separately_from_an_uploaded_one(client, settings, monkeypatch):
    signup(client)
    monkeypatch.setattr('app.llm.ask', lambda *a, **k: FAKE_FACTS)
    token = client.get('/app/settings').text.split('name="csrf" value="')[1].split('"')[0]
    client.post('/app/settings/materials/upload', data={'csrf': token},
               files={'file': ('terms.txt', b'We carry $2M general liability insurance.', 'text/plain')})
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        from uuid import uuid4
        from app.db import now
        db.execute('INSERT INTO company_facts(id,business_id,category,answer,created_at) VALUES (?,?,?,?,?)',
                  (str(uuid4()), bid, 'payment', 'Card or ACH.', now()))
    page = client.get('/app/settings').text
    assert page.count('fact-source') == 2
    assert 'fact-source">terms.txt<' in page
    assert 'fact-source">Added manually<' in page
    # Only the uploaded file's own fact counts toward its "N facts" total.
    assert '1 fact found' in page


def test_an_unsupported_file_type_is_rejected_without_calling_the_model(client, settings, monkeypatch):
    signup(client)
    monkeypatch.setattr('app.llm.ask', lambda *a, **k: pytest.fail('must not reach the model'))
    token = client.get('/app/settings').text.split('name="csrf" value="')[1].split('"')[0]
    response = client.post('/app/settings/materials/upload', data={'csrf': token},
                           files={'file': ('malware.exe', b'x', 'application/octet-stream')})
    assert response.status_code == 303
    assert 'material_error=' in response.headers['location']
    page = client.get(response.headers['location']).text
    assert 'not supported' in page


def test_adding_a_link_extracts_facts(client, settings, monkeypatch):
    signup(client)
    monkeypatch.setattr('app.llm.ask', lambda *a, **k: FAKE_FACTS)
    monkeypatch.setattr('app.collect.fetch_text', lambda url: 'We carry $2M general liability insurance.')
    token = client.get('/app/settings').text.split('name="csrf" value="')[1].split('"')[0]
    response = client.post('/app/settings/materials/link', data={'csrf': token, 'url': 'https://acme.example/terms'})
    assert response.status_code == 303
    page = client.get('/app/settings').text
    assert 'https://acme.example/terms' in page and '1 fact found' in page


def test_owner_can_edit_and_delete_a_fact_from_settings(client, settings, monkeypatch):
    signup(client)
    monkeypatch.setattr('app.llm.ask', lambda *a, **k: FAKE_FACTS)
    token = client.get('/app/settings').text.split('name="csrf" value="')[1].split('"')[0]
    client.post('/app/settings/materials/upload', data={'csrf': token},
               files={'file': ('terms.txt', b'We carry $2M general liability insurance.', 'text/plain')})
    with connect(settings.db_path) as db:
        fact_id = db.execute('SELECT id FROM company_facts').fetchone()['id']
    token = client.get('/app/settings').text.split('name="csrf" value="')[1].split('"')[0]
    response = client.post(f'/app/settings/facts/{fact_id}/update', data={'csrf': token, 'answer': 'We carry $5M coverage.'})
    assert response.status_code == 303
    assert 'We carry $5M coverage.' in client.get('/app/settings').text
    token = client.get('/app/settings').text.split('name="csrf" value="')[1].split('"')[0]
    client.post(f'/app/settings/facts/{fact_id}/delete', data={'csrf': token})
    with connect(settings.db_path) as db:
        assert db.execute('SELECT * FROM company_facts').fetchone() is None


def test_missing_facts_are_logged_but_no_longer_shown_in_settings(client, settings):
    # 2026-12 redesign: the "Missing facts" block is removed from the UI; the
    # DB data and the agent's own logging keep working underneath it.
    signup(client)
    bid = business(settings)['id']
    from app import facts
    facts.log_missing(settings, bid, None, 'guarantees')
    assert facts.list_missing(settings, bid)[0]['category'] == 'guarantees'
    page = client.get('/app/settings').text
    assert 'Missing facts' not in page and 'Guarantees' not in page
