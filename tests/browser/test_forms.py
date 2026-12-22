from playwright.sync_api import expect

from app.db import connect


def register(page, base):
    page.goto(base + '/signup')
    page.get_by_label('Business name', exact=True).fill('Browser acceptance')
    page.get_by_label('Email', exact=True).fill('browser@example.com')
    page.get_by_label('Password', exact=True).fill('Browser test password 123')
    with page.expect_response(lambda r: r.url == base + '/signup' and r.request.method == 'POST') as result:
        page.get_by_role('button', name='Continue', exact=True).click()
    assert result.value.status == 303
    assert result.value.request.headers['origin'] == base
    expect(page).to_have_url(base + '/app')


def test_signup_in_chromium(page, live_app):
    base, _ = live_app
    register(page, base)
    expect(page.get_by_role('heading', name='Browser acceptance', exact=True)).to_be_visible()


def test_login_in_chromium(page, live_app):
    base, _ = live_app
    register(page, base)
    page.get_by_role('button', name='Log out', exact=True).click()
    expect(page).to_have_url(base + '/login')
    page.get_by_label('Email', exact=True).fill('browser@example.com')
    page.get_by_label('Password', exact=True).fill('Browser test password 123')
    with page.expect_response(lambda r: r.url == base + '/login' and r.request.method == 'POST') as result:
        page.get_by_role('button', name='Continue', exact=True).click()
    assert result.value.status == 303
    assert result.value.request.headers['origin'] == base
    expect(page).to_have_url(base + '/app')


def test_settings_form_in_chromium(page, live_app):
    base, settings = live_app
    register(page, base)
    page.get_by_role('link', name='Business settings', exact=True).click()
    page.get_by_label('Mailing address (required)', exact=True).fill('123 Test Street, Austin TX 78701')
    page.get_by_label('Welcome email', exact=True).fill('Test offer for browser acceptance')
    page.get_by_label('Sender name', exact=True).fill('Browser Sender')
    with page.expect_response(lambda r: r.url == base + '/app/settings' and r.request.method == 'POST') as result:
        page.get_by_role('button', name='Save settings', exact=True).click()
    assert result.value.status == 303
    assert result.value.request.headers['origin'] == base
    expect(page.get_by_text('Settings saved.', exact=True)).to_be_visible()
    with connect(settings.db_path) as db:
        row = db.execute('SELECT postal_address,welcome_email,sender_name FROM businesses').fetchone()
        assert row['postal_address'] == '123 Test Street, Austin TX 78701'
        assert row['welcome_email'] == 'Test offer for browser acceptance'
        assert row['sender_name'] == 'Browser Sender'


def test_subscribe_links_open_paypal_in_a_new_tab(page, live_app):
    base, _ = live_app
    register(page, base)
    page.goto(base + '/app/billing')
    starter = page.get_by_role('link', name='Subscribe — $199/mo', exact=True)
    expect(starter).to_be_visible()
    assert starter.get_attribute('target') == '_blank'
    assert starter.get_attribute('href').startswith('https://www.paypal.com/')


def test_starter_import_csv_and_add_one_in_chromium(page, live_app, monkeypatch):
    import app.collect as collect
    base, settings = live_app
    register(page, base)
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET plan='starter',subscription_status='active'")
    page.reload()
    expect(page.get_by_text('Lead search is in Pro', exact=False)).to_be_visible()
    expect(page.get_by_role('button', name='Find people', exact=True)).to_have_count(0)
    page.get_by_role('link', name='Add contacts', exact=True).click()
    page.locator('details.csv-import summary').click()
    page.get_by_label('CSV file', exact=True).set_input_files({
        'name':'contacts.csv', 'mimeType':'text/csv',
        'buffer':b'email,name,note\nfirst@example.com,First,Their follow up is slow\n'})
    page.locator('details.csv-import button', has_text='Import CSV').click()
    expect(page.get_by_role('status')).to_contain_text('Added: 1')
    monkeypatch.setattr(collect, 'collect', lambda site: {
        'company': 'Second Co', 'industry': '', 'website': site, 'name': 'Second Contact',
        'role': '', 'email': 'second@example.com', 'source_url': site})
    page.fill('input[name="query"]', 'https://second.example')
    page.get_by_role('button', name='Collect data', exact=True).click()
    expect(page.get_by_text('Add to contacts?')).to_be_visible()
    page.get_by_role('button', name='Add', exact=True).click()
    expect(page.get_by_role('status')).to_contain_text('Added: 1')
    with connect(settings.db_path) as db:
        assert db.execute("SELECT count(*) FROM people WHERE stage='cold'").fetchone()[0] == 2


def test_landing_desktop_and_mobile_screenshots(page, live_app):
    from pathlib import Path
    base, _ = live_app
    output = Path(__file__).resolve().parents[2] / 'docs/screenshots'
    output.mkdir(parents=True, exist_ok=True)
    for label, viewport in [('desktop', {'width':1440,'height':1000}), ('mobile', {'width':390,'height':844})]:
        page.set_viewport_size(viewport)
        page.goto(base + '/')
        expect(page).to_have_title('Evorove — Find. Close. Next.')
        expect(page.locator('.ev-hero-h1')).to_have_text('FIND.CLOSE.NEXT.')
        expect(page.locator('.brand span')).to_have_text('Find · close · next')
        expect(page.get_by_role('link',name='Subscribe — $199/mo',exact=True)).to_be_visible()
        expect(page.get_by_role('link',name='Subscribe — $499/mo',exact=True)).to_be_visible()
        assert page.locator('body').evaluate('(body) => body.scrollWidth <= window.innerWidth')
        page.evaluate('() => document.fonts.ready')
        page.screenshot(path=str(output / f'landing-{label}.png'), full_page=True)
        page.screenshot(path=str(output / f'landing-{label}-hero.png'), full_page=False)


def test_board_desktop_and_mobile_screenshots(page, live_app):
    from pathlib import Path
    base, _ = live_app
    register(page, base)
    output = Path(__file__).resolve().parents[2] / 'docs/screenshots'
    output.mkdir(parents=True, exist_ok=True)
    for label, viewport in [('desktop', {'width':1440,'height':1000}), ('mobile', {'width':390,'height':844})]:
        page.set_viewport_size(viewport)
        page.goto(base + '/app')
        expect(page.get_by_role('heading', name='Browser acceptance', exact=True)).to_be_visible()
        page.evaluate('() => document.fonts.ready')
        assert page.evaluate('() => document.documentElement.scrollWidth === window.innerWidth')
        page.screenshot(path=str(output / f'board-{label}.png'), full_page=True)
        if viewport['width'] == 390:
            phone = page.evaluate('''() => {
              const columns = [...document.querySelectorAll('.column')];
              const board = document.querySelector('.board');
              const nav = document.querySelector('.app-header nav');
              const links = [...nav.querySelectorAll('a')];
              const brand = document.querySelector('.app-header .brand').getBoundingClientRect();
              const status = document.querySelector('.app-status').getBoundingClientRect();
              const tops = links.map((link) => link.getBoundingClientRect().top);
              return {
                titles: columns.map((column) => column.querySelector('h2').textContent),
                displays: columns.map((column) => getComputedStyle(column).display),
                tops: columns.map((column) => column.getBoundingClientRect().top),
                overflowX: getComputedStyle(board).overflowX,
                snap: getComputedStyle(board).scrollSnapType,
                scrollWidth: document.documentElement.scrollWidth,
                innerWidth: window.innerWidth,
                flexWrap: getComputedStyle(nav).flexWrap,
                linkTops: tops,
                statusBelowLogo: status.top >= brand.bottom - 1,
              };
            }''')
            text = ' '.join(phone['titles'])
            for name in ('Leads', 'In progress', 'Offer made', 'Done'):
                assert name in text
            assert phone['displays'] and all(value != 'none' for value in phone['displays'])
            assert max(phone['tops']) - min(phone['tops']) < 2
            assert phone['overflowX'] == 'auto'
            assert 'x' in phone['snap']
            assert phone['scrollWidth'] == phone['innerWidth']
            assert phone['flexWrap'] == 'nowrap'
            assert max(phone['linkTops']) - min(phone['linkTops']) < 2
            assert phone['statusBelowLogo']
