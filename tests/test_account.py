"""The /account page (2026-12 redesign): profile, photo, sign-in email
changes, password, two-step placeholder, privacy, export and deletion."""
import io
import zipfile

import pytest

from app.db import connect
from test_core import business, client, form, settings, signup


def test_account_page_shows_profile_and_sign_in(client, settings):
    signup(client)
    page = client.get('/account').text
    assert 'owner@example.com' in page
    assert 'Main email' in page
    assert 'Password' in page
    assert page.count('Email and password') == 0
    assert 'Coming soon' in page  # two-step, no Twilio keys
    assert 'Anthropic' not in page


def test_profile_name_and_timezone_save(client, settings):
    signup(client)
    assert form(client, '/account', '/account/profile', display_name='Alex Owner', timezone='America/New_York').status_code == 303
    page = client.get('/account').text
    assert 'value="Alex Owner"' in page
    assert 'value="America/New_York"' in page


def test_invalid_timezone_is_rejected(client, settings):
    signup(client)
    response = form(client, '/account', '/account/profile', display_name='Alex', timezone='Not/AZone')
    assert response.status_code == 400


def test_photo_upload_resizes_and_serves(client, settings):
    from PIL import Image
    signup(client)
    buf = io.BytesIO()
    Image.new('RGB', (900, 300), 'red').save(buf, 'PNG')
    token = client.get('/account').text.split('name="csrf" value="')[1].split('"')[0]
    response = client.post('/account/photo', data={'csrf': token},
                           files={'photo': ('me.png', buf.getvalue(), 'image/png')})
    assert response.status_code == 303 and response.headers['location'] == '/account?photo=saved'
    page = client.get('/account').text
    assert '<img src="/account/photo"' in page
    served = client.get('/account/photo')
    assert served.status_code == 200 and served.headers['content-type'] == 'image/jpeg'
    out = Image.open(io.BytesIO(served.content))
    assert max(out.size) <= 256


def test_password_change_requires_the_current_one(client, settings):
    signup(client)
    wrong = form(client, '/account', '/account/password', current_password='nope not it', new_password='a new long password')
    assert wrong.status_code == 400
    ok = form(client, '/account', '/account/password', current_password='long password 123', new_password='a new long password')
    assert ok.status_code == 303 and ok.headers['location'] == '/account?password=changed'
    assert form(client, '/app', '/logout').status_code == 303
    assert form(client, '/login', email='owner@example.com', password='a new long password').status_code == 303


def test_email_change_requires_confirmation_link(client, settings, monkeypatch):
    monkeypatch.setattr('app.account._send_system_email', lambda *a, **k: None)
    signup(client)
    sent = form(client, '/account', '/account/email', kind='change', email='new@example.com')
    assert sent.status_code == 303 and sent.headers['location'] == '/account?email=sent'
    with connect(settings.db_path) as db:
        row = db.execute("SELECT * FROM email_changes WHERE new_email='new@example.com'").fetchone()
    assert row and row['kind'] == 'change' and row['used'] == 0
    page = client.get('/account').text
    assert 'new@example.com' not in page  # not applied until the link is followed


def test_add_second_email_then_confirm_and_remove(client, settings, monkeypatch):
    monkeypatch.setattr('app.account._send_system_email', lambda *a, **k: None)
    signup(client)
    form(client, '/account', '/account/email', kind='add', email='second@example.com')
    with connect(settings.db_path) as db:
        token_row = db.execute("SELECT token_hash FROM email_changes WHERE new_email='second@example.com'").fetchone()
    assert token_row
    import hashlib
    with connect(settings.db_path) as db:
        db.execute("UPDATE email_changes SET token_hash=? WHERE new_email='second@example.com'",
                   (hashlib.sha256(b'plain-test-token').hexdigest(),))
    confirmed = client.get('/account/confirm-email', params={'token': 'plain-test-token'})
    assert confirmed.status_code == 200
    page = client.get('/account').text
    assert 'second@example.com' in page
    with connect(settings.db_path) as db:
        email_id = db.execute("SELECT id FROM user_emails WHERE email='second@example.com'").fetchone()['id']
    removed = form(client, '/account', f'/account/email/{email_id}/remove')
    assert removed.status_code == 303
    assert 'second@example.com' not in client.get('/account').text


def test_two_step_sign_in_is_disabled_without_twilio_keys(client, settings):
    signup(client)
    page = client.get('/account').text
    assert 'disabled' in page.split('name="phone"')[1].split('>')[0]
    refused = form(client, '/account', '/account/2fa', phone='+15550100')
    assert refused.status_code == 503


def test_product_news_toggle(client, settings):
    signup(client)
    bid = business(settings)['id']
    with connect(settings.db_path) as db:
        uid = db.execute('SELECT id FROM users WHERE business_id=?', (bid,)).fetchone()['id']
    assert form(client, '/account', '/account/product-news', enabled='1').status_code == 303
    with connect(settings.db_path) as db:
        assert db.execute('SELECT product_news_opt_in FROM users WHERE id=?', (uid,)).fetchone()[0] == 1


def test_download_my_data_returns_a_zip_with_contacts_and_settings(client, settings):
    signup(client)
    token = client.get('/account').text.split('name="csrf" value="')[1].split('"')[0]
    response = client.post('/account/export', data={'csrf': token})
    assert response.status_code == 200
    assert response.headers['content-type'] == 'application/zip'
    names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
    assert set(names) == {'contacts.csv', 'conversations.json', 'settings.json'}


def test_delete_account_requires_typed_delete_and_password(client, settings):
    signup(client)
    bid = business(settings)['id']
    missing_confirm = form(client, '/account', '/account/delete', confirm='nope', password='long password 123')
    assert missing_confirm.status_code == 400
    wrong_password = form(client, '/account', '/account/delete', confirm='DELETE', password='not the password')
    assert wrong_password.status_code == 400
    with connect(settings.db_path) as db:
        assert db.execute('SELECT 1 FROM businesses WHERE id=?', (bid,)).fetchone()
    done = form(client, '/account', '/account/delete', confirm='DELETE', password='long password 123')
    assert done.status_code == 303 and done.headers['location'] == '/login'
    with connect(settings.db_path) as db:
        assert not db.execute('SELECT 1 FROM businesses WHERE id=?', (bid,)).fetchone()
        assert not db.execute('SELECT 1 FROM users').fetchone()


def test_delete_account_removes_dependent_rows_without_fk_errors(client, settings, monkeypatch):
    signup(client)
    bid = business(settings)['id']
    monkeypatch.setattr('app.llm.ask', lambda *a, **k: {'facts': [
        {'category': 'licenses_insurance', 'question': 'Insured?', 'answer': 'Yes.'}]})
    token = client.get('/app/settings').text.split('name="csrf" value="')[1].split('"')[0]
    client.post('/app/settings/materials/upload', data={'csrf': token},
               files={'file': ('terms.txt', b'We carry insurance.', 'text/plain')})
    from uuid import uuid4
    from app.db import now
    with connect(settings.db_path) as db:
        pid = str(uuid4())
        db.execute("INSERT INTO people(id,business_id,email,company,pain,evidence_quote,source_url,created_at,updated_at) "
                   "VALUES (?,?,?,?,?,?,?,?,?)",
                   (pid, bid, 'lead@example.com', 'Acme Co', 'needs help', 'quote', 'https://example.com', now(), now()))
        db.execute("INSERT INTO messages(id,person_id,direction,body,created_at) VALUES (?,?,?,?,?)",
                   (str(uuid4()), pid, 'in', 'hello', now()))
        db.execute("INSERT INTO meetings(id,business_id,person_id,created_at) VALUES (?,?,?,?)",
                   (str(uuid4()), bid, pid, now()))
        db.execute("INSERT INTO follow_ups(id,business_id,person_id,due_at,created_at) VALUES (?,?,?,?,?)",
                   (str(uuid4()), bid, pid, now(), now()))
    deleted = form(client, '/account', '/account/delete', confirm='DELETE', password='long password 123')
    assert deleted.status_code == 303
    with connect(settings.db_path) as db:
        for table in ('people', 'messages', 'meetings', 'follow_ups', 'materials', 'company_facts', 'businesses', 'users'):
            assert db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0
