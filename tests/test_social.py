"""Account linking for Google and Microsoft sign-in. Provider HTTP is covered separately."""
import pytest
from fastapi import HTTPException

from app import auth
from app.db import connect, migrate
from test_core import settings


def test_new_social_login_creates_owner_and_business(settings):
    migrate(settings.db_path)
    user_id = auth.complete_social_login(settings, 'google', 'sub-new', 'NEW@example.com', 'Northwind Studio')
    with connect(settings.db_path) as db:
        user = db.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
        business = db.execute('SELECT * FROM businesses WHERE id=?', (user['business_id'],)).fetchone()
        identity = db.execute('SELECT * FROM auth_identities').fetchone()
    assert user['email'] == 'new@example.com'
    assert user['role'] == 'owner'
    assert user['password_hash'] == auth.OAUTH_ONLY_PASSWORD
    assert not auth.has_password(user)
    assert business['name'] == 'Northwind Studio'
    assert identity['provider'] == 'google'
    assert identity['subject'] == 'sub-new'
    assert identity['email'] == 'new@example.com'
    with pytest.raises(HTTPException) as error:
        auth.login(settings, 'new@example.com', 'long password 123', '127.0.0.1')
    assert error.value.status_code == 401


def test_existing_email_links_provider_and_signs_into_that_account(settings):
    migrate(settings.db_path)
    existing = auth.signup(settings, 'owner@example.com', 'long password 123', 'Acme')
    linked = auth.complete_social_login(settings, 'microsoft', 'ms-subject', 'OWNER@example.com', 'Ignored Name')
    assert linked == existing
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM users').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM businesses').fetchone()[0] == 1
        row = db.execute('SELECT * FROM auth_identities').fetchone()
    assert row['user_id'] == existing
    assert row['provider'] == 'microsoft'
    assert row['email'] == 'owner@example.com'
    assert auth.login(settings, 'owner@example.com', 'long password 123', '127.0.0.1') == existing


def test_same_subject_returns_the_original_account(settings):
    migrate(settings.db_path)
    first = auth.complete_social_login(settings, 'google', 'sub-stable', 'first@example.com', 'First')
    again = auth.complete_social_login(settings, 'google', 'sub-stable', 'first@example.com', 'Renamed')
    assert again == first
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM auth_identities').fetchone()[0] == 1
        assert db.execute('SELECT name FROM businesses').fetchone()[0] == 'First'


def test_second_subject_for_the_same_provider_is_refused(settings):
    migrate(settings.db_path)
    auth.signup(settings, 'owner@example.com', 'long password 123', 'Acme')
    auth.complete_social_login(settings, 'google', 'sub-a', 'owner@example.com', 'Acme')
    with pytest.raises(HTTPException) as error:
        auth.complete_social_login(settings, 'google', 'sub-b', 'owner@example.com', 'Acme')
    assert error.value.status_code == 409
    with connect(settings.db_path) as db:
        assert db.execute('SELECT subject FROM auth_identities').fetchone()[0] == 'sub-a'


def test_unlink_last_sign_in_method_is_forbidden(settings):
    migrate(settings.db_path)
    user_id = auth.complete_social_login(settings, 'google', 'only-sub', 'only@example.com', 'Only')
    with pytest.raises(HTTPException) as error:
        auth.unlink_identity(settings, user_id, 'google')
    assert error.value.status_code == 403
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM auth_identities').fetchone()[0] == 1
    methods = auth.sign_in_methods(settings, user_id)
    assert [item['provider'] for item in methods] == ['google']
    assert methods[0]['removable'] is False


def test_unlink_is_allowed_when_another_method_remains(settings):
    migrate(settings.db_path)
    user_id = auth.signup(settings, 'owner@example.com', 'long password 123', 'Acme')
    auth.complete_social_login(settings, 'google', 'sub-a', 'owner@example.com', 'Acme')
    auth.complete_social_login(settings, 'microsoft', 'ms-a', 'owner@example.com', 'Acme')
    auth.unlink_identity(settings, user_id, 'google')
    with connect(settings.db_path) as db:
        left = {row['provider'] for row in db.execute('SELECT provider FROM auth_identities')}
    assert left == {'microsoft'}
    assert auth.login(settings, 'owner@example.com', 'long password 123', '127.0.0.1') == user_id
    auth.unlink_identity(settings, user_id, 'microsoft')
    with connect(settings.db_path) as db:
        assert db.execute('SELECT count(*) FROM auth_identities').fetchone()[0] == 0
    with pytest.raises(HTTPException) as error:
        auth.unlink_identity(settings, user_id, 'microsoft')
    assert error.value.status_code == 404
