"""Step 7's demo seed script: refuses anything production-looking, writes
only .example addresses, and seeds ~25 people across every stage with
correspondence, company facts and missing facts."""
import pytest

from app.db import connect
from app.settings import Settings
from scripts.seed_demo import COMPANIES, DEMO_EMAIL, refuse_if_production, seed


@pytest.fixture
def settings(tmp_path):
    return Settings({'SECRET_KEY': 'test-only-' * 6, 'DB_PATH': str(tmp_path / 'demo.sqlite3'),
                     'APP_BASE_URL': 'https://localhost:8000'})


@pytest.mark.parametrize('base_url', ['https://evorove.com', 'https://www.evorove.com', 'https://app.evorove.com'])
def test_refuses_anything_that_looks_like_production(base_url):
    with pytest.raises(SystemExit):
        refuse_if_production(Settings({'SECRET_KEY': 'x', 'APP_BASE_URL': base_url}))


def test_allows_a_local_or_dev_address():
    refuse_if_production(Settings({'SECRET_KEY': 'x', 'APP_BASE_URL': 'https://localhost:8000'}))
    refuse_if_production(Settings({'SECRET_KEY': 'x', 'APP_BASE_URL': 'https://staging.example.com'}))


def test_seed_creates_the_demo_account_and_every_address_is_dot_example(settings):
    seed(settings)
    with connect(settings.db_path) as db:
        user = db.execute('SELECT * FROM users WHERE email=?', (DEMO_EMAIL,)).fetchone()
        assert user
        people = [dict(row) for row in db.execute('SELECT * FROM people WHERE business_id=?', (user['business_id'],))]
    assert len(people) == len(COMPANIES)
    for person in people:
        assert person['email'].endswith('.example')
        assert person['website'].rsplit('.', 2)[0].endswith('') and '.example' in person['website']
        assert '.example' in person['source_url']


def test_seed_covers_every_stage_and_adds_correspondence_facts_and_missing_facts(settings):
    seed(settings)
    with connect(settings.db_path) as db:
        bid = db.execute('SELECT business_id FROM users WHERE email=?', (DEMO_EMAIL,)).fetchone()[0]
        stages = {row['stage'] for row in db.execute('SELECT stage FROM people WHERE business_id=?', (bid,))}
        assert stages == {'cold', 'in_progress', 'offer_made', 'done'}
        assert db.execute('SELECT COUNT(*) FROM messages').fetchone()[0] > 0
        assert db.execute('SELECT COUNT(*) FROM company_facts WHERE business_id=?', (bid,)).fetchone()[0] >= 3
        assert db.execute('SELECT COUNT(*) FROM missing_facts WHERE business_id=?', (bid,)).fetchone()[0] == 2


def test_seed_is_idempotent(settings, capsys):
    seed(settings)
    with connect(settings.db_path) as db:
        before = db.execute('SELECT COUNT(*) FROM people').fetchone()[0]
    seed(settings)
    capsys.readouterr()
    with connect(settings.db_path) as db:
        after = db.execute('SELECT COUNT(*) FROM people').fetchone()[0]
    assert before == after
