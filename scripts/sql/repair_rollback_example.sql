-- Companion to repair_template.sql: how to undo a committed repair using its snapshot.
-- The snapshot is a full copy of the pre-change rows, so the undo is a keyed UPDATE.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

-- Reconcile before writing: the snapshot row count is the expected blast radius.
SELECT count(*) AS snap_rows FROM _bak_members_20261129 \gset
\echo 'snap_rows=':snap_rows

UPDATE members m
   SET monthly_fee_cents = b.monthly_fee_cents,
       updated_at        = b.updated_at
  FROM _bak_members_20261129 b
 WHERE m.id = b.id;

COMMIT;
