"""Paid access lasts through paid_until; after that the owner can activate again."""
from datetime import datetime, timedelta, timezone

from app import billing
from app.db import connect
from test_core import business, client, form, settings, signup


def test_paid_until_controls_access_and_admin_can_renew(client, settings):
    signup(client)
    future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    with connect(settings.db_path) as db:
        db.execute("UPDATE businesses SET plan='pro', paid_until=?, subscription_status='active'", (future,))
    assert billing.entitled(business(settings))
    with connect(settings.db_path) as db:
        db.execute('UPDATE businesses SET paid_until=?', (past,))
    assert not billing.entitled(business(settings))
    settings.values['CLIENT_ZERO_BUSINESS_ID'] = business(settings)['id']
    bid = business(settings)['id']
    assert form(client, '/admin', f'/admin/{bid}/activate/pro', payment_note='renew').status_code == 303
    assert billing.entitled(business(settings))
