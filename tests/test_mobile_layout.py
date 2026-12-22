"""Mobile-layout rules in app/static/style.css that a plain client.get() can't
exercise (there's no headless browser in this suite): section headings don't
wrap letter-by-letter, and nothing forces horizontal scroll on narrow screens.
These assert the CSS text itself, so a regression that drops a rule fails
loudly instead of only showing up in a live screenshot."""
import re
from pathlib import Path

CSS = Path(__file__).resolve().parents[1].joinpath('app', 'static', 'style.css').read_text()


def mobile_media_block():
    match = re.search(r'@media\(max-width:860px\)\{(.*?)\n\}', CSS, re.S)
    assert match, 'expected an @media(max-width:860px) block in style.css'
    return match[1]


# --- point 1: section headings stay on one line; their description wraps instead ---

def test_page_and_section_headings_do_not_wrap():
    assert 'body.cabinet h1{' in CSS and 'white-space:nowrap' in CSS.split('body.cabinet h1{')[1].split('}')[0]
    head_rule = CSS.split('.cabinet-sec-head{')[1].split('}')[0]
    assert 'flex-wrap:wrap' in head_rule
    h2_rule = CSS.split('.cabinet-sec-head h2{')[1].split('}')[0]
    assert 'white-space:nowrap' in h2_rule


# --- point 2: no horizontal scroll on the page; CRM columns stack; KPIs are 2x2 ---

def test_mobile_nav_wraps_instead_of_scrolling_or_truncating():
    mobile = mobile_media_block()
    nav_rule = mobile.split('.cabinet-nav{')[1].split('}')[0]
    assert 'flex-wrap:wrap' in nav_rule
    assert 'overflow-x' not in nav_rule


def test_mobile_kpis_are_two_by_two():
    mobile = mobile_media_block()
    kpi_rule = mobile.split('.cabinet-kpis{')[1].split('}')[0]
    assert 'repeat(2,' in kpi_rule


def test_mobile_crm_columns_stack_instead_of_a_fixed_height_row():
    mobile = mobile_media_block()
    board_rule = mobile.split('.board{')[1].split('}')[0]
    assert 'flex-direction:column' in board_rule
    column_rule = mobile.split('.column{')[1].split('}')[0]
    # A column must not keep its desktop fixed cross-axis basis (240px): in a
    # column-flex board that basis becomes a *height*, clipping every row
    # past the first few.
    assert '240px' not in column_rule
    assert 'width:100%' in column_rule


def test_mobile_main_column_does_not_force_page_wider_than_the_viewport():
    mobile = mobile_media_block()
    main_rule = mobile.split('.cabinet-main{')[1].split('}')[0]
    assert 'width:100%' in main_rule
