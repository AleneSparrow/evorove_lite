"""Capture stage 5.7/5.8/5.9 UI into docs/screenshots/. Not part of make test."""
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import uvicorn
from playwright.sync_api import sync_playwright

from app.db import connect, now
from app.keys import store as store_key
from app.main import create_app
from app.settings import Settings

OUTPUT = ROOT / 'docs' / 'screenshots'
WIDTHS = {'desktop': 1440, 'mobile': 375}


def _server(tmp):
    certificate, key = Path(tmp) / 'cert.pem', Path(tmp) / 'key.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                    '-keyout', str(key), '-out', str(certificate), '-days', '1', '-subj', '/CN=localhost'],
                   check=True, capture_output=True)
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    base = f'https://127.0.0.1:{sock.getsockname()[1]}'
    settings = Settings({
        'SECRET_KEY': 'screenshot-secret-key-messages-ui-32', 'DB_PATH': str(Path(tmp) / 'shot.sqlite3'),
        'APP_BASE_URL': base, 'LEMONSQUEEZY_API_KEY': 'fake', 'LEMONSQUEEZY_STORE_ID': '1',
        'LEMONSQUEEZY_VARIANT_STARTER': '100',
    })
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


def _activate(settings, bid):
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET plan='pro',subscription_status='active',"
                   "brief='US founders with visible pain' WHERE id=?", (bid,))
    store_key(settings, bid, 'sk-ant-test-screenshot-key')


def _seed(settings, bid):
    with connect(settings.db_path) as db:
        db.execute(
            'INSERT INTO people (id,business_id,name,email,company,role,us_state,pain,evidence_quote,'
            'source_url,stage,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('person-reed', bid, 'Dana Reed', 'dana@reeddental.example', 'Reed Dental', 'Owner', 'NY',
             'Front desk returns calls two days late', 'we call people back on Thursdays',
             'owner', 'in_progress', now(), now()))
        db.execute(
            'INSERT INTO people (id,business_id,name,email,company,role,us_state,pain,evidence_quote,'
            'source_url,stage,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('person-cole', bid, 'Alex Cole', 'alex@coledental.example', 'Cole Dental', 'Office manager', 'TX',
             'Billing follow-up takes too long', 'we chase unpaid invoices by hand',
             'owner', 'in_progress', now(), now()))
        db.execute(
            "INSERT INTO messages(id,person_id,direction,subject,body,gmail_thread_id,created_at,seen_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ('msg-out-1', 'person-reed', 'out', 'A quick question for Reed Dental',
             "Hi Dana, I noticed your front desk calls people back a couple of days late."
             "\n\n--\nNorthwind Studio\n123 Main St, New York, NY\nUnsubscribe: https://northwind.example/u/1\n",
             'thread-reed-001', now(), now()))
        db.execute(
            "INSERT INTO messages(id,person_id,direction,body,created_at) VALUES (?,?,?,?,?)",
            ('msg-in-1', 'person-reed', 'in', "Thanks for reaching out -- yes, that's a real problem for us.", now()))
        db.execute(
            "INSERT INTO messages(id,person_id,direction,subject,body,created_at,seen_at) VALUES (?,?,?,?,?,?,?)",
            ('msg-out-2', 'person-cole', 'out', 'A quick question for Cole Dental',
             'Hi Alex, quick note about invoice follow-up.', now(), now()))


def capture():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for label, width in WIDTHS.items():
            with tempfile.TemporaryDirectory() as tmp:
                base, settings, server, thread, sock = _server(tmp)
                try:
                    page = browser.new_page(ignore_https_errors=True, viewport={'width': width, 'height': 1000})
                    _register(page, base)
                    bid = _bid(settings)
                    _activate(settings, bid)
                    _seed(settings, bid)

                    page.goto(base + '/app/base?add=1')
                    page.get_by_label('Website or email').fill('https://acmeplumbing.example')
                    page.get_by_role('button', name='Collect data').click()
                    page.wait_for_selector('.collected-row, .field-hint[role=alert]')
                    page.locator('#add-contacts-panel').screenshot(
                        path=str(OUTPUT / f'base-add-contacts-{label}.png'))
                    page.locator('label:has-text("Add manually")').click()
                    page.locator('#panel-manual').scroll_into_view_if_needed()
                    page.screenshot(path=str(OUTPUT / f'base-manual-{label}.png'))

                    page.goto(base + '/app')
                    page.locator('.card', has_text='Reed Dental').click()
                    page.locator('.person-popover:popover-open').wait_for()
                    page.screenshot(path=str(OUTPUT / f'board-popover-{label}.png'))

                    page.goto(base + '/app/messages')
                    page.screenshot(path=str(OUTPUT / f'messages-list-{label}.png'), full_page=True)

                    page.goto(base + '/app/messages/person-reed')
                    page.screenshot(path=str(OUTPUT / f'messages-thread-{label}.png'), full_page=True)
                    page.close()
                finally:
                    server.should_exit = True
                    thread.join(timeout=15)
                    sock.close()
        browser.close()


if __name__ == '__main__':
    capture()
    print('wrote', OUTPUT)
