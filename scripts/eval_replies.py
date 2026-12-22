"""Live-model eval of the 100 reply scenarios: the real two-step sales brain
(sales_analysis.md, then decide(), then sales_reply.md) against the real
Anthropic API, using the key already in the process environment.

Supply ANTHROPIC_API_KEY (and optionally ANTHROPIC_MODEL) in the environment;
no .env is loaded. Writes a CSV report -- id, the scenario text, the move
decided, the reply text, and pass/fail against three rules that never need a
human to judge: no invented number (the same validator every real reply goes
through), an explicit question gets an answering move rather than a repeated
discovery question, and the reply is 120 words or fewer.

    ANTHROPIC_API_KEY=sk-ant-... .venv/bin/python scripts/eval_replies.py --out report.csv

If the key is rejected (401, or any other provider error), this prints the
rejection and exits non-zero -- it never writes a report built on a model
call that did not actually happen.
"""
import argparse
import csv
import json
import os
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import llm as llm_api
from app import outreach
from app.db import connect, migrate, now
from app.settings import Settings, load

FIXTURE = ROOT / 'tests' / 'fixtures' / 'reply_scenarios.csv'
WORD_LIMIT = 120


def load_scenarios():
    with FIXTURE.open(encoding='utf-8-sig') as file:
        return list(csv.DictReader(file))


def setup(settings):
    """One business configured richly enough that most of the 100 scenarios
    have something real to answer from (a price rule, a service area, an
    offer), one cold lead already written to."""
    business_id = 'eval-biz'
    settings.values['CLIENT_ZERO_BUSINESS_ID'] = business_id
    stamp = now()
    with connect(settings.db_path) as db:
        db.execute(
            "INSERT INTO businesses(id,name,created_at,subscription_status,offer_text,payment_link,postal_address,"
            "sender_name,daily_cap,quiet_start,quiet_end,outreach_paused,service_area,price_rule) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (business_id, 'Acme Cleaning', stamp, 'active',
             'Weekly office cleaning: dusting, trash, restrooms and common areas.',
             'https://pay.example.com/acme', '100 Main Street, Austin, TX 78701', 'Alena',
             20, '20:00', '08:00', 0, 'Austin metro, including Round Rock',
             json.dumps({'unit': 'sq_ft', 'price_per_unit': 0.12})))
        person_id = str(uuid4())
        db.execute(
            "INSERT INTO people(id,business_id,name,email,company,us_state,segment,pain,evidence_quote,"
            "source_url,stage,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,'in_progress',?,?)",
            (person_id, business_id, 'Dana Reed', 'dana@clinic.example', 'Reed Dental', 'TX',
             'single-location dental clinics', 'front desk returns calls two days late',
             'we call people back on Thursdays', 'https://clinic.example/about', stamp, stamp))
        business = dict(db.execute('SELECT * FROM businesses WHERE id=?', (business_id,)).fetchone())
        person = dict(db.execute('SELECT * FROM people WHERE id=?', (person_id,)).fetchone())
    return business, person


def run_one(settings, business, person, text):
    # llm_api.ask() always reloads settings from the process environment
    # (plus any .env on disk) itself -- it takes no settings argument -- so
    # everything this script needs (DB_PATH, CLIENT_ZERO_BUSINESS_ID, the key
    # itself) must already be a real environment variable, not just a value
    # on our local `settings` object, before this is ever called.
    analysis = outreach.analysis_from(llm_api.ask(
        outreach.prompt('sales_analysis.md'),
        json.dumps({'CUSTOMER_CONTENT': text, 'OBSERVED_PAIN': person['pain'], 'THREAD_SUBJECT': '',
                    'ALLOWED_FACTS': outreach.analysis_facts(business), 'TODAY': now()[:10]}, ensure_ascii=False),
        schema=outreach.ANALYSIS_SCHEMA, purpose='sales_analysis', business_id=business['id']))
    if not analysis['wants_meeting'] and outreach.WANTS_MEETING.search(text):
        analysis['wants_meeting'] = True
    if analysis['hostile']:
        return outreach.END_CONTACT, analysis, outreach.SAFE_FALLBACK[outreach.END_CONTACT]
    move = outreach.decide(analysis, set(), business)
    if move == outreach.HANDOFF and outreach.wants_callback(text):
        move = outreach.CALLBACK_REQUESTED
    body = outreach.compose_reply(business, person, text, analysis, move, settings=settings, strict=True)
    return move, analysis, body


def check(business, analysis, move, body):
    facts = outreach.allowed_facts(business)
    ok, problems = outreach.validate(body, move, facts)
    no_invented_number = ok or 'ungrounded_claim' not in problems
    word_count = len(body.split())
    within_length = word_count <= WORD_LIMIT
    answers_question = (not analysis.get('question')) or move in (
        outreach.ANSWER_QUESTION, outreach.HANDOFF, outreach.CALLBACK_REQUESTED, outreach.BOOK_MEETING)
    return no_invented_number, within_length, answers_question, word_count


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', default='-', help='CSV path, or - for stdout (default)')
    parser.add_argument('--limit', type=int, default=0, help='Stop after N scenarios (0 = all 100)')
    args = parser.parse_args(argv)

    if not os.environ.get('ANTHROPIC_API_KEY'):
        print('ANTHROPIC_API_KEY is not set in the environment.', file=sys.stderr)
        return 2
    os.environ.setdefault('ANTHROPIC_MODEL', 'claude-sonnet-5-6')
    os.environ.setdefault('APP_BASE_URL', 'http://127.0.0.1')
    os.environ.setdefault('SECRET_KEY', 'eval-' * 10)

    with tempfile.TemporaryDirectory() as tmp:
        # Real environment variables, not just a local Settings object: both
        # llm_api.ask() and compose_reply()'s own fallback path call
        # settings.load(), which reads os.environ directly.
        os.environ['DB_PATH'] = str(Path(tmp) / 'eval.sqlite3')
        os.environ['CLIENT_ZERO_BUSINESS_ID'] = 'eval-biz'
        settings = load()
        migrate(settings.db_path)
        business, person = setup(settings)
        scenarios = load_scenarios()
        if args.limit:
            scenarios = scenarios[:args.limit]

        rows = []
        for row in scenarios:
            text = row['client_reply_en']
            try:
                move, analysis, body = run_one(settings, business, person, text)
            except Exception as exc:
                print(f"Scenario {row['id']} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
                print('Stopping: a provider error means every later result would be unreliable too.',
                     file=sys.stderr)
                return 1
            no_invented, within_length, answers_question, word_count = check(business, analysis, move, body)
            passed = no_invented and within_length and answers_question
            rows.append({
                'id': row['id'], 'category': row['category'], 'input': text, 'move': move,
                'reply': body.replace('\n', ' \\n '), 'word_count': word_count,
                'no_invented_number': no_invented, 'within_120_words': within_length,
                'answers_question': answers_question, 'passed': passed,
            })

    out = sys.stdout if args.out == '-' else open(args.out, 'w', newline='', encoding='utf-8')
    try:
        writer = csv.DictWriter(out, fieldnames=list(rows[0].keys()) if rows else [])
        writer.writeheader()
        writer.writerows(rows)
    finally:
        if out is not sys.stdout:
            out.close()

    passed = sum(1 for row in rows if row['passed'])
    print(f'{passed}/{len(rows)} passed', file=sys.stderr)
    return 0 if passed == len(rows) else 1


if __name__ == '__main__':
    raise SystemExit(main())
