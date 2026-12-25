"""Live-model eval of the 100 reply scenarios in
tests/fixtures/reply_scenarios_v2.csv, run end to end through the real
production code path: send_first_letters + poll_replies, on a fake SMTP/IMAP
(no network for mail), with reply_rules.classify_content doing the real
deterministic routing and app.llm.ask (the real Anthropic call) reached only
where compose_reply's model-fallback path actually reaches it.

Supply ANTHROPIC_API_KEY (and optionally ANTHROPIC_MODEL) in the environment;
no .env is loaded. One well-configured business (a price rule, a service
area, a connected calendar, an offer and a payment link) so most of the 100
scenarios have a real company fact to answer from, the same way a business
that finished Settings before going live would.

Writes tests/fixtures's row id, category, the client text, the move chosen,
the reply text (if any), the path (deterministic / model / handoff /
no-reply), and whether a handoff was logged / a follow-up was scheduled, to
a CSV. Grading against the CSV's own expected_agent_behavior_ru and
ideal_reply_example_en columns is a separate pass (eval_replies_grade.py) --
this script only records what the real code actually did.

    ANTHROPIC_API_KEY=sk-ant-... .venv/bin/python scripts/eval_replies_live.py --out docs/audit/reply_eval_live.csv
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
for extra in (ROOT, ROOT / 'tests'):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

FIXTURE = ROOT / 'tests' / 'fixtures' / 'reply_scenarios_v2.csv'
PRICE_RULE = json.dumps({'unit': 'sq_ft', 'price_per_unit': 0.12})


def load_scenarios():
    with FIXTURE.open(encoding='utf-8-sig') as file:
        return list(csv.DictReader(file))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', default='-', help='CSV path, or - for stdout')
    parser.add_argument('--limit', type=int, default=0, help='Stop after N scenarios (0 = all)')
    parser.add_argument('--start', type=int, default=1, help='First scenario id to run (resume support)')
    args = parser.parse_args(argv)

    if not os.environ.get('ANTHROPIC_API_KEY'):
        print('ANTHROPIC_API_KEY is not set in the environment.', file=sys.stderr)
        return 2
    os.environ.setdefault('ANTHROPIC_MODEL', 'claude-sonnet-5-6')
    os.environ.setdefault('APP_BASE_URL', 'https://testserver')
    os.environ.setdefault('SECRET_KEY', 'eval-' * 10)

    tmp = tempfile.mkdtemp()
    os.environ['DB_PATH'] = str(Path(tmp) / 'eval.sqlite3')

    from app import outreach
    from app import llm as llm_api
    from app.db import connect, migrate, now
    from app.settings import Settings
    from test_guards import DAYTIME, make_business, make_person
    from test_outreach import FakeSmtp, fake_imap, inbound, log_events, messages, people

    settings = Settings({'SECRET_KEY': os.environ['SECRET_KEY'], 'DB_PATH': os.environ['DB_PATH'],
                         'APP_BASE_URL': os.environ['APP_BASE_URL'], 'TIMEZONE_OWNER': 'UTC'})
    migrate(settings.db_path)

    model_calls = []

    def real_llm(system, user, *, schema=None, web_search=False, max_uses=5, purpose, business_id, **_):
        model_calls.append(purpose)
        return llm_api.ask(system, user, schema=schema, web_search=web_search, max_uses=max_uses,
                           purpose=purpose, business_id=business_id)

    scenarios = load_scenarios()
    scenarios = [row for row in scenarios if int(row['id']) >= args.start]
    if args.limit:
        scenarios = scenarios[:args.limit]

    rows = []
    for row in scenarios:
        business_id = f"biz-{row['id']}"
        make_business(settings, id=business_id, price_rule=PRICE_RULE,
                      service_area='Austin metro, including Round Rock and Cedar Park',
                      offer_text='Nightly and weekly office cleaning in Austin, Round Rock and Cedar Park, month-to-month.',
                      calendar_connected=1)
        person = make_person(settings, business_id=business_id, email=f"dana+{row['id']}@clinic.example")
        smtp = FakeSmtp()
        model_calls.clear()
        text = row['client_reply_en']
        subject = text if row['id'] in ('87', '88') else 'Re: A note for Dana'
        error = None
        try:
            outreach.send_first_letters(business_id, settings=settings, send=smtp, now_utc=DAYTIME)
            outreach.poll_replies(business_id, settings=settings, send=smtp, now_utc=DAYTIME,
                                  fetch=fake_imap([inbound(text, subject=subject,
                                                            sender=person['email'])]),
                                  llm=real_llm)
        except Exception as exc:  # noqa: BLE001 -- record and keep going, never stop the whole run
            error = f'{type(exc).__name__}: {exc}'

        with connect(settings.db_path) as db:
            events = [(r[0], r[1]) for r in db.execute(
                'SELECT event,detail FROM log WHERE business_id=? ORDER BY id', (business_id,))]
        outbound = [m for m in messages(settings, person['id']) if m['direction'] == 'out']
        reply_moves = [m for m in outbound if m['move'] and m['move'] != 'greet']
        move = reply_moves[-1]['move'] if reply_moves else None
        reply_body = smtp.bodies[-1] if len(smtp.bodies) > 1 else ''
        handed_off = any(event == 'handoff_needed' for event, _ in events)
        follow_up = False
        with connect(settings.db_path) as db:
            follow_up = bool(db.execute('SELECT 1 FROM follow_ups WHERE person_id=?',
                                        (person['id'],)).fetchone())

        # contact_extract runs on every inbound reply regardless of move
        # (people_card.capture) -- real production behavior, not a sign the
        # reply text itself came from the model. Only sales_reply_fallback
        # (compose_reply's own model_fallback_reply) means the reply's
        # wording was model-written.
        reply_used_model = 'sales_reply_fallback' in model_calls
        if error:
            path = 'error'
        elif len(outbound) <= 1:
            path = 'no-reply'
        elif handed_off:
            path = 'handoff'
        elif reply_used_model:
            path = 'model'
        else:
            path = 'deterministic'

        print(f"{row['id']}: move={move} path={path}" + (f' ERROR={error}' if error else ''), file=sys.stderr)
        rows.append({
            'id': row['id'], 'category': row['category'], 'client_reply_en': text,
            'move': move or '', 'path': path, 'reply': (reply_body or '').replace('\n', ' \\n '),
            'handoff': handed_off, 'follow_up_scheduled': follow_up, 'model_calls': ','.join(model_calls),
            'error': error or '',
        })

    out = sys.stdout if args.out == '-' else open(args.out, 'w', newline='', encoding='utf-8')
    try:
        writer = csv.DictWriter(out, fieldnames=list(rows[0].keys()) if rows else [])
        writer.writeheader()
        writer.writerows(rows)
    finally:
        if out is not sys.stdout:
            out.close()

    errors = sum(1 for row in rows if row['error'])
    print(f'{len(rows)} scenarios run, {errors} errored', file=sys.stderr)
    return 0 if not errors else 1


if __name__ == '__main__':
    raise SystemExit(main())
