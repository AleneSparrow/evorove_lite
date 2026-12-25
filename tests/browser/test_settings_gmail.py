"""Screenshots of Settings → Mailbox for the Gmail connect report."""
from pathlib import Path

from playwright.sync_api import expect

from app.db import connect
from app.settings import encrypt_password
from test_forms import register


def test_settings_mailbox_screenshots(page, live_app):
    base, settings = live_app
    register(page, base)
    output = Path(__file__).resolve().parents[2] / 'docs/screenshots'
    output.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({'width': 1280, 'height': 1100})
    page.goto(base + '/app/settings')
    # 2026-12 cabinet redesign: the unconnected-state provider tile reads just
    # "Gmail" (an icon tile), not "Connect Gmail" -- that literal wording only
    # survives on the reconnect-flow button, checked again at the bottom.
    expect(page.get_by_role('button', name='Gmail', exact=True)).to_be_visible()
    page.evaluate('() => document.fonts.ready')
    page.screenshot(path=str(output / 'settings-gmail-connect.png'), full_page=True)
    # "Other email" is now four provider tiles (Yahoo/iCloud/Zoho/Other); the
    # last one is the old generic SMTP/IMAP form.
    other = page.locator('#your-mailbox details.cabinet-provider-details').last
    other.locator('summary').click()
    expect(other.get_by_label('Email address', exact=True)).to_be_visible()
    page.evaluate('() => document.fonts.ready')
    page.screenshot(path=str(output / 'settings-other-provider.png'), full_page=True)

    with connect(settings.db_path) as db:
        db.execute(
            "UPDATE businesses SET gmail_address=?,gmail_status='connected',gmail_refresh_token_enc=?",
            ('owner@gmail.com', encrypt_password(settings, 'refresh-token')))
    page.reload()
    expect(page.get_by_text('owner@gmail.com', exact=True)).to_be_visible()
    expect(page.locator('#your-mailbox .cabinet-stat')).to_contain_text('Connected')
    expect(page.get_by_role('button', name='Disconnect', exact=True)).to_be_visible()
    page.evaluate('() => document.fonts.ready')
    page.screenshot(path=str(output / 'settings-gmail-connected.png'), full_page=True)

    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET gmail_status='reconnect_needed',outreach_paused=1")
    page.reload()
    expect(page.get_by_text('Reconnect needed', exact=True)).to_be_visible()
    expect(page.get_by_role('button', name='Connect Gmail', exact=True)).to_be_visible()
    page.evaluate('() => document.fonts.ready')
    page.screenshot(path=str(output / 'settings-gmail-reconnect.png'), full_page=True)
