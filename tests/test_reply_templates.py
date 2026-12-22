"""Every template-driven move renders correctly with and without optional
company facts, stays under 80 words, and never contains a link or an
invented number -- these are prepared sentences filled in with the
business's own fields, never model output."""
import re

from app import reply_rules as rules
from app import reply_templates as templates

BUSINESS_FULL = {'sender_name': 'Ana Smith', 'name': 'Acme', 'offer_text': 'Acme installs a documented workflow.',
                 'service_area': 'Austin and Round Rock'}
BUSINESS_BARE = {'sender_name': 'Ana Smith', 'name': 'Acme', 'offer_text': '', 'service_area': ''}

LINK_RE = re.compile(r'https?://|www\.', re.IGNORECASE)
# A template may legitimately echo a number the caller handed it (price_line,
# the client's own words in {problem}) -- what must never appear is a bare
# digit the template itself introduced, so this only looks for currency/percent
# symbols the template text could have invented on its own.
INVENTED_NUMBER_RE = re.compile(r'[$€£]\s*\d|\b\d{1,3}%')


def _word_count(text):
    return len(text.split())


def test_ask_discovery_has_no_optional_fields_and_rotates():
    seen = {templates.ask_discovery(i) for i in range(5)}
    assert len(seen) == 5  # all 5 variants are distinct and reachable
    for text in seen:
        assert _word_count(text) <= 80
        assert not LINK_RE.search(text)
        assert not INVENTED_NUMBER_RE.search(text)


def test_confirm_need_with_and_without_a_problem():
    with_problem = templates.confirm_need({'problem': 'late callbacks'}, 0)
    assert 'late callbacks' in with_problem
    assert 'None' not in with_problem
    without_problem = templates.confirm_need({'problem': ''}, 0)
    assert without_problem and 'None' not in without_problem
    for rotation in range(4):
        for analysis in ({'problem': 'late callbacks'}, {'problem': ''}, {}):
            text = templates.confirm_need(analysis, rotation)
            assert text and _word_count(text) <= 80
            assert not LINK_RE.search(text)


def test_present_value_needs_offer_text_and_falls_back_to_none():
    assert templates.present_value({'offer_text': ''}, 0) is None
    assert templates.present_value({}, 0) is None
    with_area = templates.present_value(BUSINESS_FULL, 0)
    assert BUSINESS_FULL['offer_text'] in with_area
    assert BUSINESS_FULL['service_area'] in with_area
    without_area = templates.present_value({'offer_text': 'Acme does the work.', 'service_area': ''}, 0)
    assert 'Acme does the work.' in without_area
    assert 'None' not in without_area
    for rotation in range(3):
        for business in (BUSINESS_FULL, {'offer_text': 'Acme does the work.', 'service_area': ''}):
            text = templates.present_value(business, rotation)
            assert text and _word_count(text) <= 80
            assert not LINK_RE.search(text)
            assert not INVENTED_NUMBER_RE.search(text)


def test_diagnose_objection_rotates_and_stays_short():
    seen = {templates.diagnose_objection(i) for i in range(5)}
    assert len(seen) == 5
    for text in seen:
        assert _word_count(text) <= 80
        assert not LINK_RE.search(text)


def test_answer_objection_covers_every_cause_and_defaults_safely():
    for cause in ('affordability', 'value', 'trust', 'fit', 'authority'):
        for rotation in range(3):
            text = templates.answer_objection({'objection_cause': cause}, BUSINESS_FULL, rotation)
            assert text and _word_count(text) <= 80
            assert not LINK_RE.search(text)
            assert not INVENTED_NUMBER_RE.search(text)
    # An unrecognized or missing cause still renders something safe, never a crash.
    fallback = templates.answer_objection({'objection_cause': 'something_new'}, BUSINESS_FULL, 0)
    assert fallback and 'None' not in fallback
    no_cause = templates.answer_objection({}, BUSINESS_FULL, 0)
    assert no_cause and 'None' not in no_cause


def test_offer_intro_and_nurture_have_no_optional_fields():
    for fn, count in ((templates.offer_intro, 3), (templates.nurture, 4)):
        seen = {fn(i) for i in range(count)}
        assert len(seen) == count
        for text in seen:
            assert _word_count(text) <= 80
            assert not LINK_RE.search(text)
            assert not INVENTED_NUMBER_RE.search(text)


def test_answer_question_needs_a_fact_or_returns_none():
    # Asking about price with no price line available: no guess, model fallback.
    assert templates.answer_question({'asks_price': True}, BUSINESS_FULL, '', 0) is None
    priced = templates.answer_question({'asks_price': True}, BUSINESS_FULL, '$1,800.00', 0)
    assert '$1,800.00' in priced
    # Asking about area with no service_area on file: no guess, model fallback.
    assert templates.answer_question({'asks_area': True}, BUSINESS_BARE, '', 0) is None
    area = templates.answer_question({'asks_area': True}, BUSINESS_FULL, '', 0)
    assert BUSINESS_FULL['service_area'] in area
    # Neither flag set: nothing a template can answer, model fallback.
    assert templates.answer_question({}, BUSINESS_FULL, '', 0) is None
    for rotation in range(3):
        text = templates.answer_question({'asks_price': True}, BUSINESS_FULL, '$2,400.00', rotation)
        assert text and _word_count(text) <= 80
        assert '$2,400.00' in text


def test_book_meeting_intro_has_no_optional_fields():
    seen = {templates.book_meeting_intro(i) for i in range(3)}
    assert len(seen) == 3
    for text in seen:
        assert _word_count(text) <= 80
        assert not LINK_RE.search(text)


def test_render_dispatches_by_move_and_falls_back_to_none_for_handoff():
    # A move render() answers for.
    assert templates.render(rules.ASK_DISCOVERY, {}, BUSINESS_FULL, {}, 0)
    assert templates.render(rules.PRESENT_VALUE, {}, BUSINESS_BARE, {}, 0) is None
    # A move render() never answers for -- composed elsewhere in outreach.py.
    assert templates.render(rules.HANDOFF, {}, BUSINESS_FULL, {}, 0) is None
    assert templates.render(rules.END_CONTACT, {}, BUSINESS_FULL, {}, 0) is None


def test_every_template_variant_in_the_module_is_under_80_words():
    """A blanket sweep over every literal variant list in the module, filled
    with its worst-case (longest) optional text, so a future added variant
    is covered without having to remember to list it here by name."""
    pools = [templates.ASK_DISCOVERY, templates.CONFIRM_NEED_WITH_PROBLEM, templates.CONFIRM_NEED_GENERIC,
            templates.PRESENT_VALUE_WITH_AREA, templates.PRESENT_VALUE_PLAIN, templates.DIAGNOSE_OBJECTION,
            templates.OFFER_INTRO, templates.NURTURE, templates.ANSWER_QUESTION_PRICE,
            templates.ANSWER_QUESTION_AREA, templates.BOOK_MEETING_INTRO]
    for cause_pool in templates.ANSWER_OBJECTION_BY_CAUSE.values():
        pools.append(cause_pool)
    long_fill = {'problem': 'a long-winded and fully spelled out description of the exact problem',
                'offer': 'Acme installs a documented lead follow-up workflow across every location.',
                'area': 'Austin, Round Rock, Cedar Park, Georgetown, and the surrounding area',
                'sender': 'Alexandra', 'price': '$12,345.00 for the full three-location rollout'}
    for pool in pools:
        for variant in pool:
            try:
                text = variant.format(**long_fill)
            except (KeyError, IndexError):
                text = variant
            assert _word_count(text) <= 80, variant
            assert not LINK_RE.search(text), variant
