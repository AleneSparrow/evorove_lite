# Reply coverage: rules vs. model, against the 100-scenario fixture

Source: `tests/fixtures/reply_scenarios_v2.csv` (100 real client replies),
copied into `tests/fixtures/reply_scenarios_v2.csv` in this repo and exercised
end to end by `tests/test_reply_scenarios.py`. All numbers below are the
actual routing under `app/reply_rules.py` + `app/reply_templates.py` +
`app/outreach.py`, not estimates.

## The 100, by what happens to them

| Group | Count | What sends |
|---|---:|---|
| Never replied to (bounce, stale mailbox, spam-filter/deliverability notice, sender-verification link, a ticket or read receipt) | 6 | Nothing — `classify_system` stops the pipeline before any reply logic runs. |
| Ends the conversation (opt-out, profanity, a legal/spam complaint, plain hostility) | 12 | The server's own fixed end-of-contact wording. No model. |
| Auto-reply / out-of-office, detected from the subject and skipped | 2 | Nothing. |
| **Gets an actual, reasoned reply** | **80** | See below. |

Of the 80 that get a real reply:

| How it's answered | Count | Examples |
|---|---:|---|
| A rules-matched **template**, filled with a real company fact | 22 | The discovery question, an objection diagnosed or answered by its cause, a price/service-area question where `price_rule`/`service_area` is actually set, the meeting-booking intro. |
| The server's own **fixed wording** for a specific situation | 27 | A follow-up deferral, a callback acknowledgement, a referral to someone else, "the contact is gone" (left/retired/personal email/wrong company/passed away), the three honesty questions (is this a bot / who are you / how did you find us), a fact correction. |
| **model_fallback** — no company fact backs the question, so the model writes the one reply, constrained to `offer_text`/`price_rule`/`service_area`/the postal address, validated before it can send | 31 | "Do you have references?", "Are you licensed and insured?", "What's your minimum contract length?", "Can you guarantee 100% satisfaction?" — anything a template would have had to guess at. |

**22 + 27 = 49 of the 80 replied-to scenarios are fully deterministic — no
model call at all.** The other 31 reach the model, but only to phrase an
answer the rules already scoped down to known facts; `validate()` is the
backstop either way.

## Handoff, narrowed to two cases

Only **2 of the 100** scenarios ever become a `handoff` to a human — both are
a direct "I don't do business over email" / "I don't handle this" request.
Nothing else hands off, including every FAQ-style question with no backing
fact: those go to `model_fallback` instead of a human, per the corrected
spec. A callback request with a phone number and a time gets its own
`callback_requested` move (not a handoff) so it reaches the owner's
attention without the reply itself bouncing a real question to a person.

`app/critical.py`'s `CRITICAL_SITUATIONS` list ships empty — the owner adds
entries later — but the matching mechanism is real and wired into
`classify_content`; `tests/test_reply_rules.py` proves it fires correctly
once a pattern is added.

## Tests

- `tests/test_reply_rules.py` — all 100 fixture rows against
  `classify_system`/`classify_stop`/`classify_content` by exact rule name,
  5+ paraphrases per major intent, 30 unrelated/benign emails that must
  never trip the stop list, and the critical-situations wiring.
- `tests/test_reply_templates.py` — every template renders with and without
  its optional company fact (and returns `None`, not a guess, when the fact
  is missing), stays at or under 80 words, and contains no link and no
  number the template itself invented.
- `tests/test_reply_scenarios.py` — all 100 scenarios end to end through
  `send_first_letters` + `poll_replies` on a fake SMTP/IMAP, asserting the
  real move and side effects (stop-list, follow-up scheduling, referral,
  handoff).
- Full suite: `932 passed`.
