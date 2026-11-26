# evorove_lite — общий контракт (читают все агенты первым)

Owner: Alena. Talk to her in Russian. Code, UI and every customer-facing string in English. Market: US B2B. Client 0 = Evorove selling its own subscription.

## Why
The current system (repos evorove, evorove-crm, evorove_lead) is ~65k lines, 3 services talking over HTTP, 3 Postgres DBs, SearxNG, a React SPA, SMS/WhatsApp/calendar/quotes/LoRA. It broke silently for a week because one service lost another's address. We are rebuilding the SAME customer-facing behaviour as one small program. The old repos stay as read-only reference: copy proven logic (prompts, policy, guards), do not copy architecture.

## Hard limits
- One process: Python 3.12, FastAPI + Jinja2 templates (+ htmx from a vendored file, no CDN, no Node build). One `uvicorn` worker.
- One database: SQLite file in WAL mode via stdlib `sqlite3` (thin helper module, no ORM). Migrations = numbered `.sql` files applied at startup.
- Scheduler inside the process (a small asyncio loop or APScheduler). No cron containers, no queues, no Redis, no Docker required.
- Mail: stdlib `smtplib` (587 STARTTLS) and `imaplib`. LLM: official `anthropic` SDK; web search via Claude's server-side web search tool — no SearxNG, no scraping libraries beyond `httpx` + `selectolax` for fetching a company's own page when Claude needs it.
- Dependencies: fastapi, uvicorn, jinja2, anthropic, httpx, selectolax, itsdangerous (sessions), argon2-cffi (passwords), pytest. Anything else needs the owner's yes.
- Own code target ≤ 3,000 lines (tests excluded). RAM ≤ 150 MB idle. If you exceed, say why.
- Never print, log or commit secrets. Settings come from one `.env` the owner fills. No git push / merge without the owner's yes.
- AI output is untrusted: validate enums, required fields, and that every quoted evidence string is a verbatim substring of the fetched source. Never invent price, discount, guarantee, slot, gender or region.

## Repo
https://github.com/AleneSparrow/evorove_lite (empty, created by the owner on 3 Nov 2026). Local path: /Users/alenakulish/dev/evorove_lite. Agent 1 copies this contract into the new repo as docs/CONTRACT.md in its first commit, so later agents read it from there.

## Repo layout
```
app/
  main.py          # FastAPI app, routes, startup (migrations, scheduler)
  db.py            # sqlite helpers + migrations runner
  settings.py      # .env -> dataclass
  auth.py          # signup/login/reset, sessions, roles (owner/staff)
  billing.py       # Lemon Squeezy checkout + webhook (+ test-mode allowlist)
  board.py         # board queries + person timeline
  search.py        # cycle 1: brief -> Claude web search -> grounded people -> Cold
  outreach.py      # cycle 2: first letter, IMAP replies, sales moves, offer, Done
  guards.py        # unsubscribe, postal address, suppression, quiet hours, daily cap
  llm.py           # one place that calls Anthropic, counts tokens, enforces budgets
  keys.py          # per-business Anthropic keys; resolve/available; pause on 401/credits
  notify.py        # Telegram daily summary + failure alerts
  scheduler.py
  templates/       # landing, faq, legal, auth, board, settings, unsubscribe
  static/          # css, htmx.min.js, images
migrations/001_init.sql ...
tests/
scripts/import_from_railway.py   # step 2
```

## Database (migrations/001_init.sql) — the only shared truth
```sql
CREATE TABLE businesses (id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL,
  plan TEXT, subscription_status TEXT NOT NULL DEFAULT 'incomplete', ls_customer_id TEXT, ls_subscription_id TEXT,
  offer_text TEXT, payment_link TEXT, postal_address TEXT, sender_name TEXT,
  smtp_host TEXT, smtp_port INTEGER, smtp_user TEXT, smtp_password_enc TEXT,
  imap_host TEXT, imap_port INTEGER, imap_user TEXT, imap_password_enc TEXT,
  daily_cap INTEGER NOT NULL DEFAULT 20, quiet_start TEXT DEFAULT '20:00', quiet_end TEXT DEFAULT '08:00',
  outreach_paused INTEGER NOT NULL DEFAULT 1, brief TEXT);
CREATE TABLE users (id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL,
  business_id TEXT REFERENCES businesses(id), role TEXT NOT NULL DEFAULT 'owner', created_at TEXT NOT NULL);
CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), expires_at TEXT NOT NULL);
CREATE TABLE password_resets (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires_at TEXT NOT NULL, used INTEGER DEFAULT 0);
CREATE TABLE people (id TEXT PRIMARY KEY, business_id TEXT NOT NULL REFERENCES businesses(id),
  name TEXT, role TEXT, email TEXT NOT NULL, company TEXT, website TEXT, us_state TEXT, segment TEXT,
  pain TEXT NOT NULL, evidence_quote TEXT NOT NULL, source_url TEXT NOT NULL,
  stage TEXT NOT NULL CHECK (stage IN ('cold','in_progress','offer_made','done','lost')) DEFAULT 'cold',
  last_move TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE (business_id, email));
CREATE TABLE messages (id TEXT PRIMARY KEY, person_id TEXT NOT NULL REFERENCES people(id),
  direction TEXT NOT NULL CHECK (direction IN ('out','in')), subject TEXT, body TEXT NOT NULL,
  smtp_message_id TEXT, in_reply_to TEXT, move TEXT, created_at TEXT NOT NULL);
CREATE TABLE suppressions (business_id TEXT NOT NULL, email TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY (business_id, email));
CREATE TABLE payments (id TEXT PRIMARY KEY, business_id TEXT, person_id TEXT, source TEXT NOT NULL,
  event_name TEXT, test_mode INTEGER NOT NULL DEFAULT 0, amount_cents INTEGER, raw_event_id TEXT UNIQUE, created_at TEXT NOT NULL);
CREATE TABLE runs (id TEXT PRIMARY KEY, business_id TEXT, kind TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
  status TEXT, found INTEGER DEFAULT 0, sent INTEGER DEFAULT 0, tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0, error TEXT);
CREATE TABLE log (id INTEGER PRIMARY KEY AUTOINCREMENT, business_id TEXT, person_id TEXT, event TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL);
```
Changing this schema = new numbered migration + tell the other agents in the PR description.
BYOK keys live in `migrations/014_provider_keys.sql` (`provider_keys`). Client-0 never uses that table for the live call.

## Client results (migrations/010_client_metrics.sql)
`/dashboard` counts from `people`, `messages` (out=sent, in=inbound, move=offer), `payments`, and `meetings`. It does not count `log` — that table stays an operational journal (`sent` / `inbound` / `offer` / `payment_recorded`). `/app/metrics` is unchanged.

`businesses.calendar_connected` INTEGER NOT NULL DEFAULT 0. `0` hides Meetings booked; `1` shows the booked-meeting count. Calendar (task 25) owns connecting the mailbox/calendar and writing rows. Do not insert meetings from the dashboard.

```sql
CREATE TABLE meetings (
  id TEXT PRIMARY KEY,
  business_id TEXT NOT NULL REFERENCES businesses(id),
  person_id TEXT REFERENCES people(id),
  status TEXT NOT NULL CHECK (status IN ('booked','cancelled')) DEFAULT 'booked',
  created_at TEXT NOT NULL,
  starts_at TEXT,
  ends_at TEXT,
  timezone TEXT,
  google_event_id TEXT,
  meet_link TEXT,
  location TEXT
);
```
`status`: `booked` (counts on Results; the person card shows “Meeting booked”), `cancelled` (kept for history, not counted, not shown on the card). Calendar writes rows; do not create a second meetings table.

Slot fields (migrations/012_meeting_slot.sql): `starts_at` and `ends_at` are UTC ISO-8601 instants. The card date is `starts_at`, shown in the business calendar timezone (`businesses.calendar_timezone` from migrations/015_google_calendar.sql). `timezone` is the IANA zone the guest sees. `google_event_id`, `meet_link`, and `location` are set when a Google event exists. Calendar (task 25) owns connecting the calendar and INSERT/UPDATE; keep these columns and statuses. Do not CREATE TABLE meetings again.

## Module interfaces (stable — implement exactly these names)
```python
# search.py
def run_search(business_id: str, *, limit: int = 20, dry_run: bool = False) -> list[dict]: ...
# returns grounded candidates; when not dry_run inserts them into people (stage='cold'), dedup by (business_id,email), skips suppressed.

# outreach.py
def send_first_letters(business_id: str) -> int: ...          # cold people without an 'out' message, respecting guards
def poll_replies(business_id: str) -> int: ...                # IMAP -> messages(in) -> next move -> reply
def record_payment(business_id: str, person_id: str, source: str) -> None: ...  # -> stage 'done'

# billing.py
def payment_link_for(business, person_id: str) -> str: ...     # checkout URL carrying business_id + person_id in custom_data

# guards.py
def can_send(business_id: str, email: str, now_utc) -> tuple[bool, str]: ...    # reason when False
def footer(business_id: str, person_id: str) -> str: ...                        # unsubscribe link + postal address

# llm.py
def ask(system: str, user: str, *, schema: dict | None = None, web_search: bool = False, max_uses: int = 5, purpose: str, business_id: str) -> dict: ...
# single entry to Anthropic. business_id is a required keyword — the key is resolved on that call
# (no global/ContextVar for the API key). Client-0 uses ANTHROPIC_API_KEY from .env; every other
# business uses only its own encrypted row. Tokens are logged to runs for that business_id.
# Refuses when daily token budget (DAILY_TOKEN_BUDGET, default 400000) is spent.

# keys.py
def available(settings, business_id: str) -> bool: ...
# Gate for search, send, poll, replies, and any chat widget. True for client-0; otherwise True
# only when that business has a valid Anthropic key. Scheduler skips a business when this is False.
```

## Settings (.env names)
APP_BASE_URL, SECRET_KEY, DB_PATH, ANTHROPIC_API_KEY, ANTHROPIC_MODEL, MODEL_PRICES_PATH, DAILY_TOKEN_BUDGET, LEMONSQUEEZY_API_KEY, LEMONSQUEEZY_WEBHOOK_SECRET, LEMONSQUEEZY_STORE_ID, LEMONSQUEEZY_VARIANT_STARTER, LEMONSQUEEZY_VARIANT_PRO, BILLING_TEST_MODE_ALLOWED_EMAILS, SYSTEM_SMTP_HOST/PORT/USER/PASSWORD/FROM (password reset + trial ending notice + summaries), TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, CLIENT_ZERO_BUSINESS_ID, TIMEZONE_OWNER=Asia/Ho_Chi_Minh, TRIAL_MAX_SENDS (default 30), TRIAL_MAX_SEARCH_RUNS (default 1), GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET (Connect Gmail; optional until the button is used), MS_CLIENT_ID, MS_CLIENT_SECRET (Continue with Microsoft; optional until the button is used).

## Reference code to read (copy logic, not structure)
- First letter / pain-first: evorove `src/persistence/outbound_first_touch.py`, `src/persistence/outreach_service.py` (`draft_first_email`), commits of 26 Oct 2026 "Pain first, then touch".
- Sales moves: evorove `src/engine/sales_policy.py`, `src/ai/sales_prompts.py`, `src/ai/sales_response_prompts.py`, `src/ai/sales_models.py`, `src/engine/sales_response_validator.py`.
- Guards: evorove `src/persistence/email_outreach_service.py`, `src/persistence/email_inbox_service.py`, unsubscribe route `src/api/routes/unsubscribe.py`.
- Billing: evorove `src/persistence/billing_service.py`, `src/persistence/lemonsqueezy_client.py`.
- Search: evorove_lead `marketing_analysis.py`, `decision_maker_llm.py`, `market_signal_llm.py`, `selection.py`, `client_zero.py`, `owner-materials/`, `docs/cycle-1-contract.md`.
- Site copy: evorove `web/app/src/content/` (legal.ts, faq.ts), `web/app/src/pages/Landing.tsx`.
