"""Step 5 "Your materials": uploads, the one-time model extraction into
company_facts, the owner's edit/delete of a fact, and the missing-facts log
a recognized-but-unanswered question writes to."""
from app import facts
from app.db import connect
from test_guards import make_business, settings  # noqa: F401


def test_add_file_validates_type_and_size(settings):
    make_business(settings)
    material_id, error = facts.add_file(settings, 'biz-1', 'price-list.pdf', 'application/pdf', b'%PDF-1.4 fake')
    assert material_id and error is None
    _, error = facts.add_file(settings, 'biz-1', 'malware.exe', 'application/octet-stream', b'x')
    assert error == 'That file type is not supported.'
    _, error = facts.add_file(settings, 'biz-1', 'big.txt', 'text/plain', b'x' * (facts.MAX_SIZE + 1))
    assert error == 'Files must be 10 MB or smaller.'


def test_add_file_stores_bytes_under_the_business(settings):
    make_business(settings)
    material_id, _ = facts.add_file(settings, 'biz-1', 'terms.txt', 'text/plain', b'We are insured for $2M.')
    with connect(settings.db_path) as db:
        row = dict(db.execute('SELECT * FROM materials WHERE id=?', (material_id,)).fetchone())
    assert row['status'] == 'pending' and row['kind'] == 'file'
    from pathlib import Path
    assert Path(row['path']).read_bytes() == b'We are insured for $2M.'


def test_add_link_requires_a_url(settings):
    make_business(settings)
    material_id, error = facts.add_link(settings, 'biz-1', '')
    assert material_id is None and error == 'Enter a page link.'
    material_id, error = facts.add_link(settings, 'biz-1', 'https://acme.example/pricing')
    assert material_id and error is None


def test_extract_saves_facts_from_the_models_structured_answer(settings):
    make_business(settings)
    material_id, _ = facts.add_file(settings, 'biz-1', 'terms.txt', 'text/plain',
                                    b'We carry $2M general liability insurance. No long-term contract required.')

    def stub_llm(system, user, **kwargs):
        return {'facts': [
            {'category': 'licenses_insurance', 'question': 'Are you insured?', 'answer': 'We carry $2M general liability insurance.'},
            {'category': 'contract_terms', 'question': '', 'answer': 'No long-term contract required.'},
            {'category': 'bogus_category', 'question': '', 'answer': 'Falls back to other.'},
            {'category': 'other', 'question': '', 'answer': '   '},  # blank answer is dropped
        ]}

    saved = facts.extract(settings, 'biz-1', material_id, llm=stub_llm)
    assert len(saved) == 3
    rows = facts.list_facts(settings, 'biz-1')
    categories = {row['category'] for row in rows}
    assert categories == {'licenses_insurance', 'contract_terms', 'other'}
    with connect(settings.db_path) as db:
        status = db.execute('SELECT status FROM materials WHERE id=?', (material_id,)).fetchone()[0]
    assert status == 'extracted'


def test_extract_marks_an_unreadable_file_failed_without_calling_the_model(settings):
    make_business(settings)
    material_id, _ = facts.add_file(settings, 'biz-1', 'price-list.pdf', 'application/pdf', b'%PDF-1.4 binary')

    def boom(*a, **k):
        raise AssertionError('must not call the model for an unreadable file')

    assert facts.extract(settings, 'biz-1', material_id, llm=boom) == []
    with connect(settings.db_path) as db:
        row = dict(db.execute('SELECT * FROM materials WHERE id=?', (material_id,)).fetchone())
    assert row['status'] == 'failed' and row['error']


def test_extract_marks_failed_instead_of_crashing_when_the_model_is_unavailable(settings):
    # A readable file whose extraction call hits ProviderKeyError (no platform
    # key, invalid, or out of credit) must degrade the same way an unreadable
    # file does, not propagate and 500 the upload request.
    from app.keys import ProviderKeyError
    make_business(settings)
    material_id, _ = facts.add_file(settings, 'biz-1', 'terms.txt', 'text/plain', b'We carry $2M insurance.')

    def unavailable(*a, **k):
        raise ProviderKeyError('missing')

    assert facts.extract(settings, 'biz-1', material_id, llm=unavailable) == []
    with connect(settings.db_path) as db:
        row = dict(db.execute('SELECT * FROM materials WHERE id=?', (material_id,)).fetchone())
    assert row['status'] == 'failed' and row['error']


def test_owner_can_edit_and_delete_a_fact(settings):
    make_business(settings)
    material_id, _ = facts.add_file(settings, 'biz-1', 'terms.txt', 'text/plain', b'Guaranteed for 90 days.')
    facts.extract(settings, 'biz-1', material_id,
                  llm=lambda *a, **k: {'facts': [{'category': 'guarantees', 'answer': 'Guaranteed for 90 days.'}]})
    fact_id = facts.list_facts(settings, 'biz-1')[0]['id']
    assert facts.update_fact(settings, 'biz-1', fact_id, 'Guaranteed for 180 days.')
    assert facts.list_facts(settings, 'biz-1')[0]['answer'] == 'Guaranteed for 180 days.'
    assert facts.update_fact(settings, 'biz-1', fact_id, '   ') is False  # a blank answer is rejected
    facts.delete_fact(settings, 'biz-1', fact_id)
    assert facts.list_facts(settings, 'biz-1') == []


def test_fact_for_category_reads_the_most_recent(settings):
    make_business(settings)
    material_id, _ = facts.add_file(settings, 'biz-1', 'a.txt', 'text/plain', b'x')
    facts.extract(settings, 'biz-1', material_id,
                  llm=lambda *a, **k: {'facts': [{'category': 'payment', 'answer': 'We take card or ACH.'}]})
    assert facts.fact_for_category(settings, 'biz-1', 'payment') == 'We take card or ACH.'
    assert facts.fact_for_category(settings, 'biz-1', 'team_contacts') is None


def test_log_missing_records_who_asked_and_lists_recent_first(settings):
    make_business(settings)
    from test_guards import make_person
    person = make_person(settings, name='Dana Reed', email='dana@clinic.example')
    facts.log_missing(settings, 'biz-1', person['id'], 'licenses_insurance')
    rows = facts.list_missing(settings, 'biz-1')
    assert len(rows) == 1
    assert rows[0]['category'] == 'licenses_insurance' and rows[0]['asked_by'] == 'Dana Reed'
    assert rows[0]['category_label'] == 'Licenses & insurance'
