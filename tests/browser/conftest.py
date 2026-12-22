"""Real HTTPS uvicorn and Chromium, isolated from owner's DB and external services."""
import socket
import subprocess
import threading
import time

import pytest
import uvicorn
from playwright.sync_api import sync_playwright

from app.main import create_app
from app.settings import Settings


@pytest.fixture(scope='session')
def chromium():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        yield browser
        browser.close()


@pytest.fixture
def live_app(tmp_path, monkeypatch):
    certificate, key = tmp_path / 'cert.pem', tmp_path / 'key.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                    '-keyout', str(key), '-out', str(certificate), '-days', '1', '-subj', '/CN=localhost'],
                   check=True, capture_output=True)
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    base = f'https://127.0.0.1:{sock.getsockname()[1]}'
    settings = Settings({'SECRET_KEY': 'browser-test-only-' * 4, 'DB_PATH': str(tmp_path / 'browser.sqlite3'),
                         'APP_BASE_URL': base,
                         'PAYPAL_STARTER_URL': 'https://www.paypal.com/webapps/billing/plans/starter-test',
                         'PAYPAL_PRO_URL': 'https://www.paypal.com/webapps/billing/plans/pro-test'})
    app = create_app(settings, scheduler_enabled=False)
    server = uvicorn.Server(uvicorn.Config(app,
                            ssl_keyfile=str(key), ssl_certfile=str(certificate), log_level='error',
                            access_log=False, proxy_headers=False, loop='asyncio'))
    thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started:
            if not thread.is_alive() or time.monotonic() >= deadline:
                raise RuntimeError('Browser test server failed to start')
            time.sleep(.02)
        yield base, settings
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        sock.close()
        assert not thread.is_alive(), 'Browser test server did not stop'


@pytest.fixture
def page(chromium, live_app):
    # Only a generated test certificate; never changes the user's browser trust store.
    context = chromium.new_context(ignore_https_errors=True, service_workers='block')
    page = context.new_page()
    yield page
    context.close()
