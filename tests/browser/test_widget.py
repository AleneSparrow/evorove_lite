from pathlib import Path

from playwright.sync_api import expect

from app import chat, widget
from app.db import connect
from app.keys import store
from tests.browser.test_forms import register


def test_widget_on_a_stub_page_sends_and_gets_a_reply(page, live_app, monkeypatch):
    base, settings = live_app
    register(page, base)
    with connect(settings.db_path) as db:
        db.execute(
            "UPDATE businesses SET postal_address=?,offer_text=?,payment_link=?,sender_name=?,"
            "widget_enabled=1,widget_sites=?,outreach_paused=0",
            ('123 Test Street, Austin TX 78701', 'We recover missed calls for clinics.',
             'https://pay.example.com/acme', 'Maya Chen', '127.0.0.1'))
    key = widget.ensure_key(settings, db_id(settings))
    store(settings, db_id(settings), 'sk-ant-test-xxxx')

    def fake_reply(biz, who, message_row, *, settings=None, business_id=None):
        return ('ask_discovery', 'Yes. One location, and you can stop when the book is full.')

    monkeypatch.setattr(widget, 'reply_fn', fake_reply)
    page.goto(base + '/widget/demo?key=' + key)
    expect(page.get_by_role('heading', name='Harbor Dental')).to_be_visible()
    wait_for_widget(page)
    host = page.locator('[data-evorove="widget"]')
    launcher = host.evaluate_handle(
        "node => node.shadowRoot.querySelector('.launcher')")
    launcher.as_element().click()
    box = page.locator('[data-evorove="widget"]')
    page.evaluate("""() => {
        const root = document.querySelector("[data-evorove='widget']").shadowRoot;
        root.querySelector('textarea').value = 'Can you start with one location?';
        root.querySelector('form').dispatchEvent(new Event('submit', {cancelable: true, bubbles: true}));
    }""")
    page.wait_for_function("""() => {
        const root = document.querySelector("[data-evorove='widget']").shadowRoot;
        return Array.from(root.querySelectorAll('.bubble')).some(
            node => node.textContent.includes('Yes. One location'));
    }""")
    with connect(settings.db_path) as db:
        person = db.execute("SELECT * FROM people WHERE source_url='website-chat'").fetchone()
        assert person['stage'] == 'in_progress'


def db_id(settings):
    with connect(settings.db_path) as db:
        return db.execute('SELECT id FROM businesses').fetchone()[0]


def wait_for_widget(page):
    expect(page.locator('[data-evorove="widget"]')).to_have_count(1, timeout=10000)
    page.wait_for_function("""() => {
        const host = document.querySelector("[data-evorove='widget']");
        const panel = host && host.shadowRoot && host.shadowRoot.querySelector('.panel');
        return panel && getComputedStyle(panel).backgroundColor !== 'rgba(0, 0, 0, 0)';
    }""")


def test_task_24_screenshots(page, live_app, monkeypatch):
    base, settings = live_app
    register(page, base)
    with connect(settings.db_path) as db:
        db.execute(
            "UPDATE businesses SET postal_address=?,offer_text=?,payment_link=?,sender_name=?,"
            "widget_enabled=1,widget_sites=?,widget_notify=1,widget_accent=?,outreach_paused=0",
            ('123 Test Street, Austin TX 78701', 'We recover missed calls for clinics.',
             'https://pay.example.com/acme', 'Maya Chen', '127.0.0.1', '#ff4d1a'))
    key = widget.ensure_key(settings, db_id(settings))
    store(settings, db_id(settings), 'sk-ant-test-xxxx')

    def fake_reply(biz, who, message_row, *, settings=None, business_id=None):
        return ('ask_discovery', 'Yes. One location, and you can stop when the book is full.')

    monkeypatch.setattr(widget, 'reply_fn', fake_reply)
    output = Path(__file__).resolve().parents[2] / 'docs/screenshots'
    output.mkdir(parents=True, exist_ok=True)

    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(base + '/widget/demo?key=' + key)
    expect(page.get_by_role('heading', name='Harbor Dental')).to_be_visible()
    wait_for_widget(page)
    page.evaluate("""() => {
        const root = document.querySelector("[data-evorove='widget']").shadowRoot;
        root.querySelector('.launcher').click();
    }""")
    page.evaluate("""() => {
        const root = document.querySelector("[data-evorove='widget']").shadowRoot;
        root.querySelector('textarea').value = 'Can you start with one location?';
        root.querySelector('form').dispatchEvent(new Event('submit', {cancelable: true, bubbles: true}));
    }""")
    page.wait_for_function("""() => {
        const root = document.querySelector("[data-evorove='widget']").shadowRoot;
        return Array.from(root.querySelectorAll('.bubble')).some(
            node => node.textContent.includes('Yes. One location'));
    }""")
    page.evaluate('() => document.fonts.ready')
    page.screenshot(path=str(output / 'widget-demo-desktop.png'), full_page=True)
    page.set_viewport_size({'width': 390, 'height': 844})
    page.screenshot(path=str(output / 'widget-demo-mobile.png'), full_page=True)

    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(base + '/app/settings')
    expect(page.get_by_text('Chat on your website')).to_be_visible()
    page.locator('#chat-on-your-website').scroll_into_view_if_needed()
    page.evaluate('() => document.fonts.ready')
    page.screenshot(path=str(output / 'settings-chat-desktop.png'), full_page=True)

    with connect(settings.db_path) as db:
        person = dict(db.execute("SELECT * FROM people WHERE source_url='website-chat'").fetchone())
        bid = db.execute('SELECT id FROM businesses').fetchone()[0]
    token = chat.token_for(settings, bid, person['id'])
    page.goto(base + '/c/' + token)
    expect(page.get_by_role('heading', name='Maya Chen')).to_be_visible()
    page.evaluate('() => document.fonts.ready')
    page.screenshot(path=str(output / 'chat-page-desktop.png'), full_page=True)

    page.goto(base + '/app')
    page.locator('.person-link', has_text='Website visitor').click()
    expect(page.locator('.person-popover:popover-open').get_by_text('Website chat')).to_be_visible()
    page.evaluate('() => document.fonts.ready')
    page.screenshot(path=str(output / 'board-website-chat-desktop.png'), full_page=True)
