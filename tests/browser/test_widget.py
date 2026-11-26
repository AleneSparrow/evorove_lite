from playwright.sync_api import expect

from app import widget
from app.db import connect
from tests.browser.test_forms import register


def test_widget_on_a_stub_page_sends_and_gets_a_reply(page, live_app, monkeypatch):
    base, settings, _ = live_app
    register(page, base)
    with connect(settings.db_path) as db:
        db.execute(
            "UPDATE businesses SET postal_address=?,offer_text=?,payment_link=?,sender_name=?,"
            "widget_enabled=1,widget_sites=?,outreach_paused=0",
            ('123 Test Street, Austin TX 78701', 'We recover missed calls for clinics.',
             'https://pay.example.com/acme', 'Maya Chen', '127.0.0.1'))
    key = widget.ensure_key(settings, db_id(settings))

    def fake_reply(biz, who, message_row, *, settings=None):
        return ('ask_discovery', 'Yes. One location, and you can stop when the book is full.')

    monkeypatch.setattr(widget, 'reply_fn', fake_reply)
    page.goto(base + '/widget/demo?key=' + key)
    expect(page.get_by_role('heading', name='Harbor Dental')).to_be_visible()
    host = page.locator('[data-evorove="widget"]')
    expect(host).to_have_count(1)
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
