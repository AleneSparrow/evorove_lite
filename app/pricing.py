"""Quote arithmetic: the model never computes a price, only phrases the
sentence around a number this module already produced. Ported logic, no
architecture: one business may configure one PRICE_RULE (price per square
foot, per hour, per unit); the quantities a customer states in their own
words are read by regex, not guessed.
"""
import json
import re

LOCATIONS_RE = re.compile(r'(\d+)\s*(?:offices?|locations?|sites?|buildings?|stores?|properties|clinics?)', re.I)
AREA_RE = re.compile(r'(\d[\d,]*)\s*(?:sq(?:uare)?\.?\s*(?:ft|feet)|sqft)', re.I)
FREQUENCY_RE = re.compile(r'(\d+)\s*(?:x|times?)\s*(?:a|per)?\s*week', re.I)
HOURS_RE = re.compile(r'(\d+(?:\.\d+)?)\s*hours?', re.I)


def extract_quantities(text):
    """Only the quantities actually written, as a dict. Never invents one."""
    text = text or ''
    result = {}
    locations = LOCATIONS_RE.search(text)
    if locations:
        result['locations'] = int(locations.group(1))
    area = AREA_RE.search(text)
    if area:
        result['area_sq_ft'] = int(area.group(1).replace(',', ''))
    frequency = FREQUENCY_RE.search(text)
    if frequency:
        result['visits_per_week'] = int(frequency.group(1))
    hours = HOURS_RE.search(text)
    if hours:
        result['hours'] = float(hours.group(1))
    return result


def load_rule(business):
    """The owner's configured PRICE_RULE, or None when they have not set one.
    {"unit": "sq_ft"|"hour"|"item"|"visit", "price_per_unit": 0.12, "minimum": 50}
    (minimum is optional)."""
    raw = (business or {}).get('price_rule')
    if not raw:
        return None
    try:
        rule = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(rule, dict) or 'price_per_unit' not in rule:
        return None
    try:
        float(rule['price_per_unit'])
    except (TypeError, ValueError):
        return None
    return rule


def quote(business, text):
    """(ok, result). When ok, result has the computed numbers to quote. When
    not, result['missing'] names what is still needed -- a price rule the
    owner never configured, or a quantity the customer never stated. Code
    computes every number here; nothing is left for the model to guess."""
    rule = load_rule(business)
    if not rule:
        return False, {'missing': ['price_rule']}
    quantities = extract_quantities(text)
    unit = rule.get('unit', 'unit')
    price = float(rule['price_per_unit'])
    missing = []
    if unit == 'sq_ft' and 'area_sq_ft' not in quantities:
        missing.append('square footage')
    if unit == 'hour' and 'hours' not in quantities:
        missing.append('hours')
    if 'locations' not in quantities and unit != 'hour':
        missing.append('number of locations')
    if missing:
        return False, {'missing': missing, 'unit': unit}
    if unit == 'hour':
        per_visit = round(quantities['hours'] * price, 2)
        result = {'per_visit': per_visit, 'unit': unit, 'hours': quantities['hours']}
    else:
        per_visit = round(quantities['locations'] * quantities.get('area_sq_ft', 1) * price, 2)
        result = {'per_visit': per_visit, 'unit': unit, 'locations': quantities['locations'],
                  'area_sq_ft': quantities.get('area_sq_ft')}
    minimum = rule.get('minimum')
    if minimum is not None:
        try:
            result['per_visit'] = max(result['per_visit'], round(float(minimum), 2))
        except (TypeError, ValueError):
            pass
    if 'visits_per_week' in quantities:
        result['visits_per_week'] = quantities['visits_per_week']
        result['weekly'] = round(result['per_visit'] * quantities['visits_per_week'], 2)
    return True, result


def quote_facts(result):
    """One ALLOWED_FACTS line with the computed numbers, so the model can
    quote them verbatim but invent nothing further."""
    if result.get('unit') == 'hour':
        base = f"${result['per_visit']:,.2f} for {result['hours']:g} hours at the booked rate."
    else:
        base = (f"${result['per_visit']:,.2f} per visit "
                f"({result['locations']} location(s) x {result['area_sq_ft']:,} sq ft at the booked rate).")
    if 'weekly' in result:
        base += f" ${result['weekly']:,.2f} per week at {result['visits_per_week']} visits a week."
    return base + ' Exact price confirmed after a walk-through.'


def missing_facts(result, rule_unit=''):
    unit = result.get('unit') or rule_unit
    missing = result.get('missing') or []
    if missing == ['price_rule']:
        return ''
    label = {'sq_ft': 'per square foot', 'hour': 'per hour', 'item': 'per item', 'visit': 'per visit'}.get(
        unit, 'per unit')
    return f"We price {label}. To quote exactly, ask for: {', '.join(missing)}."
