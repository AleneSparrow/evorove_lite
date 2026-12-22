"""Situations the owner alone decides are always worth a human, whatever the
rules or the model would otherwise do. Starts empty -- nothing is critical by
default -- but the mechanism is real: add a pattern here (or have the owner's
own settings populate this list later) and it takes effect immediately.
"""
import re

# Each entry: (name, compiled pattern). A match's name is what gets logged, so
# name entries for what they catch, not for the inbound message that found them.
CRITICAL_SITUATIONS: list[tuple[str, re.Pattern]] = []


def match(text):
    """The first matching situation's name, or None. Checked against the
    customer's own words only -- never a reason to invent a fact in reply."""
    text = text or ''
    for name, pattern in CRITICAL_SITUATIONS:
        if pattern.search(text):
            return name
    return None
