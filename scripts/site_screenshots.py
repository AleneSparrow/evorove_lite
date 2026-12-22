"""2026-12 redesign: screenshots of the finished CRM, Contacts,
Conversations, Settings, Account and Plans pages, plus the landing
page's Pro plan card, at 1440 and 375 widths -- docs/screenshots/site-*.png.

Not part of make test. Run: .venv/bin/python scripts/site_screenshots.py
"""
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

from app import llm
from app.db import connect
from app.main import create_app
from app.settings import Settings
from scripts.seed_demo import DEMO_EMAIL, DEMO_PASSWORD, seed

OUTPUT = ROOT / 'docs' / 'screenshots'
WIDTHS = {'1440': 1440, '375': 375}

FAKE_FACTS = {'facts': [
    {'category': 'guarantees', 'question': 'Do you guarantee the work?', 'answer': '90-day guarantee on every visit.'},
]}


def _server(tmp):
    certificate, key = Path(tmp) / 'cert.pem', Path(tmp) / 'key.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                    '-keyout', str(key), '-out', str(certificate), '-days', '1', '-subj', '/CN=localhost'],
                   check=True, capture_output=True)
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    base = f'https://127.0.0.1:{sock.getsockname()[1]}'
    settings = Settings({
        'SECRET_KEY': 'screenshot-secret-key-site-complete-32', 'DB_PATH': str(Path(tmp) / 'shot.sqlite3'),
        'APP_BASE_URL': base, 'PAYPAL_STARTER_URL': 'https://paypal.example/starter',
        'PAYPAL_PRO_URL': 'https://paypal.example/pro',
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


def _login(page, base):
    page.goto(base + '/login')
    page.get_by_label('Email', exact=True).fill(DEMO_EMAIL)
    page.get_by_label('Password', exact=True).fill(DEMO_PASSWORD)
    page.get_by_role('button', name='Continue', exact=True).click()
    page.wait_for_url('**/app')


def _person_id(settings, company):
    with connect(settings.db_path) as db:
        return db.execute('SELECT id FROM people WHERE company=?', (company,)).fetchone()[0]


def capture():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    llm.ask = lambda *a, **k: FAKE_FACTS  # no real model call during screenshotting
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for label, width in WIDTHS.items():
            with tempfile.TemporaryDirectory() as tmp:
                base, settings, server, thread, sock = _server(tmp)
                try:
                    seed(settings)
                    page = browser.new_page(ignore_https_errors=True, viewport={'width': width, 'height': 1000})
                    _login(page, base)

                    page.goto(base + '/app')
                    page.screenshot(path=str(OUTPUT / f'site-crm-list-{label}.png'), full_page=True)

                    page.locator('.person-link', has_text='Reed Dental').click()
                    page.locator('.person-popover:popover-open').wait_for()
                    page.screenshot(path=str(OUTPUT / f'site-crm-card-{label}.png'))

                    page.goto(base + '/app/stage/in_progress')
                    page.screenshot(path=str(OUTPUT / f'site-crm-table-{label}.png'), full_page=True)

                    page.goto(base + '/app/base')
                    page.screenshot(path=str(OUTPUT / f'site-contacts-{label}.png'), full_page=True)

                    import app.collect as collect
                    collect.collect = lambda site: {
                        'company': 'Fresh Leads Co', 'industry': 'Janitorial Services', 'website': site,
                        'name': 'Robin Fresh', 'role': 'Owner', 'email': '', 'source_url': site}
                    page.fill('input[name="query"]', 'https://freshleads.example')
                    page.get_by_role('button', name='Collect data').click()
                    page.locator('.collected-row').wait_for()
                    page.screenshot(path=str(OUTPUT / f'site-contacts-preview-{label}.png'), full_page=True)

                    page.goto(base + '/app/conversations')
                    page.screenshot(path=str(OUTPUT / f'site-conversations-list-{label}.png'), full_page=True)

                    page.goto(base + '/app/conversations/' + _person_id(settings, 'Reed Dental'))
                    page.screenshot(path=str(OUTPUT / f'site-conversations-thread-{label}.png'), full_page=True)

                    page.goto(base + '/app/settings')
                    page.screenshot(path=str(OUTPUT / f'site-settings-{label}.png'), full_page=True)
                    page.fill('#add-keyword', 'plumbing')
                    page.wait_for_selector('#keyword-suggestions:not([hidden])')
                    page.wait_for_timeout(200)
                    page.locator('#industry').screenshot(path=str(OUTPUT / f'site-settings-industry-{label}.png'))

                    page.goto(base + '/app/settings')
                    page.locator('#your-mailbox').screenshot(path=str(OUTPUT / f'site-settings-mailbox-{label}.png'))

                    upload_file = Path(tmp) / 'price-list.txt'
                    upload_file.write_text('We offer a 90-day guarantee on every visit.')
                    page.set_input_files('input[name="file"]', str(upload_file))
                    page.get_by_role('button', name='Browse & upload', exact=True).click()
                    page.wait_for_url('**/app/settings*material*')
                    page.wait_for_timeout(200)
                    page.locator('#docs').screenshot(
                        path=str(OUTPUT / f'site-settings-materials-{label}.png'))

                    page.goto(base + '/account')
                    page.screenshot(path=str(OUTPUT / f'site-account-{label}.png'), full_page=True)

                    page.goto(base + '/app/billing')
                    page.screenshot(path=str(OUTPUT / f'site-billing-{label}.png'), full_page=True)

                    page.goto(base + '/')
                    page.locator('.price-card.featured').scroll_into_view_if_needed()
                    page.locator('.price-card.featured').screenshot(path=str(OUTPUT / f'site-pricing-pro-{label}.png'))

                    page.close()
                finally:
                    server.should_exit = True
                    thread.join(timeout=15)
                    sock.close()
    print(f'Screenshots written to {OUTPUT}')


if __name__ == '__main__':
    capture()
