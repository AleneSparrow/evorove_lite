ALTER TABLE businesses ADD COLUMN paid_until TEXT;
ALTER TABLE businesses ADD COLUMN payment_note TEXT;
UPDATE businesses SET plan='trial' WHERE subscription_status='on_trial' OR plan IS NULL OR plan='';
UPDATE businesses SET trial_ends_at=datetime(created_at, '+7 days')
  WHERE plan='trial' AND (trial_ends_at IS NULL OR trial_ends_at='');
UPDATE businesses SET paid_until=subscription_ends_at
  WHERE plan IN ('starter','pro') AND paid_until IS NULL AND subscription_ends_at IS NOT NULL;
UPDATE businesses SET paid_until=datetime('now', '+30 days')
  WHERE plan IN ('starter','pro') AND subscription_status='active' AND paid_until IS NULL;
