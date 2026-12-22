"""Quote arithmetic: code computes it, the model only phrases the sentence
around it (see app/pricing.py and outreach.price_facts_line)."""
import json

from app import pricing


def biz(**over):
    fields = {'price_rule': json.dumps({'unit': 'sq_ft', 'price_per_unit': 0.12}), 'offer_text': ''}
    fields.update(over)
    return fields


def test_extract_quantities_reads_only_what_is_written():
    quantities = pricing.extract_quantities(
        'Send me a quote for 3 offices, about 5,000 sq ft each, cleaned 3x a week.')
    assert quantities == {'locations': 3, 'area_sq_ft': 5000, 'visits_per_week': 3}
    assert pricing.extract_quantities('How much does it cost?') == {}


def test_full_quote_matches_the_worked_example():
    ok, result = pricing.quote(biz(), 'Send me a quote for 3 offices, about 5,000 sq ft each, cleaned 3x a week.')
    assert ok
    assert result['per_visit'] == 1800.0
    assert result['weekly'] == 5400.0
    facts = pricing.quote_facts(result)
    assert '$1,800.00' in facts and '$5,400.00' in facts
    assert 'walk-through' in facts


def test_a_single_location_with_no_frequency_has_no_weekly_figure():
    ok, result = pricing.quote(biz(), '1 office, 2,000 sq ft.')
    assert ok
    assert result['per_visit'] == 240.0
    assert 'weekly' not in result


def test_missing_quantities_ask_instead_of_guessing():
    ok, result = pricing.quote(biz(), 'How much does it cost?')
    assert not ok
    assert 'number of locations' in result['missing'] and 'square footage' in result['missing']
    assert 'per square foot' in pricing.missing_facts(result, 'sq_ft')


def test_no_price_rule_configured_is_not_answerable():
    ok, result = pricing.quote({'price_rule': None}, 'Send me a quote for 3 offices, 5000 sq ft each.')
    assert not ok and result['missing'] == ['price_rule']
    assert pricing.missing_facts(result) == ''  # nothing to tell the model: there is no rule to quote by


def test_hourly_rule():
    ok, result = pricing.quote(biz(price_rule=json.dumps({'unit': 'hour', 'price_per_unit': 45})),
                               'What is the rate for 3 hours of work?')
    assert ok and result['per_visit'] == 135.0
    assert '$135.00' in pricing.quote_facts(result)


def test_an_optional_minimum_floors_a_small_quote():
    rule = biz(price_rule=json.dumps({'unit': 'sq_ft', 'price_per_unit': 0.12, 'minimum': 100}))
    ok, result = pricing.quote(rule, '1 office, 500 sq ft.')  # 500 * 0.12 = $60, below the $100 minimum
    assert ok
    assert result['per_visit'] == 100.0
    ok, result = pricing.quote(rule, '3 offices, 5,000 sq ft each, cleaned 3x a week.')  # well above it
    assert result['per_visit'] == 1800.0 and result['weekly'] == 5400.0  # weekly uses the floored per-visit


def test_malformed_price_rule_is_treated_as_absent():
    assert pricing.load_rule({'price_rule': 'not json'}) is None
    assert pricing.load_rule({'price_rule': '{"unit": "sq_ft"}'}) is None  # no price_per_unit
    assert pricing.load_rule({'price_rule': None}) is None
