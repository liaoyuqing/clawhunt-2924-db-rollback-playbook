\set ON_ERROR_STOP on
BEGIN;
CREATE TEMP TABLE _capture (row_id uuid, op text, payload jsonb) ON COMMIT DROP;
\copy _capture FROM 'E:/pgtmp2924/scenario_a_change_log_capture.csv' WITH (FORMAT csv, HEADER true)
INSERT INTO members (id, org_id, site_id, full_name, monthly_fee_cents, joined_on, created_at) SELECT (payload->>'id')::uuid, (payload->>'org_id')::uuid, (payload->>'site_id')::uuid, payload->>'full_name', (payload->>'monthly_fee_cents')::bigint, (payload->>'joined_on')::date, now() FROM _capture WHERE op = 'insert' ON CONFLICT (id) DO NOTHING;
UPDATE members SET monthly_fee_cents = monthly_fee_cents + 500 WHERE full_name LIKE '发布后新增会员%';
COMMIT;
