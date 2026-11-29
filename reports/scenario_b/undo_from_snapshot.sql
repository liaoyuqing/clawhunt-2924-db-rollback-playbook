\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
UPDATE members m SET monthly_fee_cents = b.monthly_fee_cents
  FROM _bak_members_20261129 b WHERE m.id = b.id;
COMMIT;
