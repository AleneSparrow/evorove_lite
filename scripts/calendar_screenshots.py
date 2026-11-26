"""Capture Calendar UI into docs/screenshots/. Not part of make test."""
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import uvicorn
from playwright.sync_api import sync_playwright

from app import calendar, outreach
from app.db import connect, now
from app.main import create_app
from app.settings import Settings, encrypt_secret
from test_calendar import FakeGoogle

OUTPUT = ROOT / 'docs' / 'screenshots'
NY = timezone(timedelta(hours=-5))
NOW = datetime(2026, 11, 30, 9, 0, tzinfo=NY)  # Monday, after the 26 Nov screenshot date
MEETING_START = datetime(2026, 11, 30, 12, 0, tzinfo=NY)
MEETING_END = MEETING_START + timedelta(minutes=30)


def _server(tmp):
    certificate, key = Path(tmp) / 'cert.pem', Path(tmp) / 'key.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                    '-keyout', str(key), '-out', str(certificate), '-days', '1', '-subj', '/CN=localhost'],
                   check=True, capture_output=True)
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    base = f'https://127.0.0.1:{sock.getsockname()[1]}'
    settings = Settings({
        'SECRET_KEY': 'screenshot-secret-key-calendar-ui-32',
        'DB_PATH': str(Path(tmp) / 'shot.sqlite3'),
        'APP_BASE_URL': base,
        'GOOGLE_CLIENT_ID': 'shot.apps.googleusercontent.com',
        'GOOGLE_CLIENT_SECRET': 'shot-secret',
        'LEMONSQUEEZY_API_KEY': 'fake', 'LEMONSQUEEZY_STORE_ID': '1',
        'LEMONSQUEEZY_VARIANT_STARTER': '100',
    })
    calendar.list_calendars = lambda *args, **kwargs: [
        {'id': 'primary', 'summary': 'Work', 'primary': True}]
    app = create_app(settings, scheduler_enabled=False)
    server = uvicorn.Server(uvicorn.Config(
        app, ssl_keyfile=str(key), ssl_certfile=str(certificate),
        log_level='error', access_log=False, proxy_headers=False, loop='asyncio'))
    thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if not thread.is_alive() or time.monotonic() >= deadline:
            raise RuntimeError('screenshot server failed to start')
        time.sleep(.02)
    return base, settings, server, thread, sock


def _register(page, base):
    page.goto(base + '/signup')
    page.get_by_label('Business name', exact=True).fill('Northwind Studio')
    page.get_by_label('Email', exact=True).fill('owner@northwind.example')
    page.get_by_label('Password', exact=True).fill('Screenshot password 123')
    page.get_by_role('button', name='Continue', exact=True).click()
    page.wait_for_url('**/app')


def _bid(settings):
    with connect(settings.db_path) as db:
        return db.execute('SELECT id FROM businesses').fetchone()[0]


def _seed_connected(settings, bid):
    with connect(settings.db_path) as db:
        db.execute(
            '''UPDATE businesses SET calendar_connected=1, google_refresh_token_enc=?,
               google_calendar_id=?, google_calendar_summary=?, calendar_timezone=?,
               calendar_duration_min=?, calendar_buffer_min=? WHERE id=?''',
            (encrypt_secret(settings, 'refresh-shot'), 'primary', 'Work', 'America/New_York',
             30, 15, bid))


def _insert_person(db, bid, pid, name, email, company):
    db.execute(
        '''INSERT INTO people(id,business_id,name,email,company,role,us_state,pain,
           evidence_quote,source_url,stage,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (pid, bid, name, email, company, 'Owner', 'NY',
         'Front desk returns calls two days late', 'we call people back on Thursdays',
         'https://clinic.example/about', 'in_progress', now(), now()))


def _seed_person(settings, bid):
    pid = 'person-shot'
    with connect(settings.db_path) as db:
        _insert_person(db, bid, 'person-busy', 'Alex Cole', 'alex@other.example', 'Cole Dental')
        db.execute(
            '''INSERT INTO meetings (id,business_id,person_id,status,created_at,starts_at,ends_at,timezone)
               VALUES (?,?,?,?,?,?,?,?)''',
            ('meet-busy', bid, 'person-busy', 'booked', now(),
             MEETING_START.astimezone(timezone.utc).isoformat(),
             MEETING_END.astimezone(timezone.utc).isoformat(), 'America/New_York'))
        _insert_person(db, bid, pid, 'Dana Reed', 'dana@clinic.example', 'Reed Dental')
        biz = calendar.load_business(db, bid)
        person = dict(db.execute('SELECT * FROM people WHERE id=?', (pid,)).fetchone())
    letter = outreach.compose_reply(
        biz, person, 'Can we meet this week?',
        {**outreach.ANALYSIS_FIELDS, 'wants_meeting': True}, outreach.BOOK_MEETING,
        llm=lambda *args, **kwargs: {'body': 'Here are the next times that work.'},
        settings=settings, google=FakeGoogle(), now_utc=NOW)
    if 'example.invalid' in letter or '/book/placeholder' in letter:
        raise RuntimeError('slot letter used a placeholder book link')
    if '12:00 PM' in letter:
        raise RuntimeError('letter offered a slot already booked in meetings')
    token = letter.split('/book/', 1)[1].split()[0]
    with connect(settings.db_path) as db:
        db.execute(
            "INSERT INTO messages(id,person_id,direction,subject,body,move,created_at) VALUES (?,?,?,?,?,?,?)",
            ('msg-slots', pid, 'out', 'Re: times', letter, 'book_meeting', now()))
    return pid, f'{settings.base_url}/book/{token}'


def _give_dana_the_meeting(settings, pid):
    with connect(settings.db_path) as db:
        db.execute('UPDATE meetings SET person_id=? WHERE id=?', (pid, 'meet-busy'))
        db.execute("DELETE FROM people WHERE id='person-busy'")


def capture():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        base, settings, server, thread, sock = _server(tmp)
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                page = browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 1000})
                _register(page, base)
                bid = _bid(settings)
                page.goto(base + '/app/settings')
                page.locator('.calendar-settings').scroll_into_view_if_needed()
                page.locator('.calendar-settings').screenshot(
                    path=str(OUTPUT / 'calendar-settings-disconnected.png'))
                _seed_connected(settings, bid)
                page.goto(base + '/app/settings')
                page.locator('.calendar-settings').scroll_into_view_if_needed()
                page.locator('.calendar-settings').screenshot(
                    path=str(OUTPUT / 'calendar-settings-connected.png'))
                pid, link = _seed_person(settings, bid)
                page.goto(link)
                page.get_by_role('heading', name='Confirm this time').wait_for()
                page.locator('.narrow').screenshot(path=str(OUTPUT / 'calendar-book-page.png'))
                page.goto(base + '/app?person=' + pid)
                page.locator('.message.out').first.wait_for()
                page.locator('.message.out').first.screenshot(
                    path=str(OUTPUT / 'calendar-slot-offer.png'))
                _give_dana_the_meeting(settings, pid)
                page.goto(base + '/app?person=' + pid)
                page.locator('.meeting-booked').first.wait_for()
                page.screenshot(path=str(OUTPUT / 'calendar-meeting-booked.png'), full_page=True)
                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=15)
            sock.close()


if __name__ == '__main__':
    capture()
    print('wrote', OUTPUT)
