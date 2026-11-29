-- ============================================================================
-- Data-repair template: one transaction + row-count reconciliation + snapshot.
--
-- Run with:
--   psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 \
--        -v table=members -v snap_date=20261129 -v expected_rows=1234 \
--        -v where_clause="monthly_fee_cents < 100" \
--        -v set_clause="monthly_fee_cents = monthly_fee_cents * 100" \
--        -f scripts/sql/repair_template.sql
--
-- Rules enforced by this template:
--   1. Everything happens inside one transaction (BEGIN ... COMMIT or ROLLBACK).
--   2. The affected row count is measured BEFORE the UPDATE and compared with the
--      caller-supplied expectation; a mismatch rolls the whole repair back.
--   3. A pre-change snapshot _bak_<table>_<date> is created in that same
--      transaction, so the snapshot exists if and only if the repair committed.
--   4. The post-UPDATE count is measured again and must be 0, i.e. the predicate
--      no longer selects any row.
--   5. The snapshot carries a retention comment, so the 30-day purge job can find
--      it without a hard-coded list of table names.
--
-- Parameters (pass with -v; the defaults below are a working example):
--   table          target table, a plain identifier
--   snap_date      YYYYMMDD used in the snapshot name
--   expected_rows  number of rows the operator expects to change
--   where_clause   predicate selecting exactly the rows to repair
--   set_clause     assignment list of the repair
-- ============================================================================

\set ON_ERROR_STOP on

-- Defaults only fill in what the caller did not pass. A bare \set would
-- overwrite the -v value and the operator would silently repair the example
-- predicate instead of the intended one.
\if :{?table}
\else
  \set table members
\endif
\if :{?snap_date}
\else
  \set snap_date 20261129
\endif
\if :{?expected_rows}
\else
  \set expected_rows 0
\endif
-- psql joins the arguments of \set without spaces unless they are quoted, so
-- a predicate with spaces has to be quoted here. On the command line the shell
-- keeps the spaces and the quotes are not part of the value.
\if :{?where_clause}
\else
  \set where_clause 'deleted_at IS NULL AND monthly_fee_cents < 100'
\endif
\if :{?set_clause}
\else
  \set set_clause 'monthly_fee_cents = monthly_fee_cents * 100'
\endif

-- The snapshot name is built in SQL rather than by :table_:snap_date: psql
-- reads a variable name greedily, so _bak_:table_:snap_date would look for a
-- variable called table_ and leave the bare token in the statement.
SELECT format('_bak_%s_%s', :'table', :'snap_date') AS snap_table \gset

\echo '== repair session =='
\echo 'table=':table' snapshot=':snap_table' expected_rows=':expected_rows

BEGIN;

-- A repair must never queue behind an unbounded lock; fail fast instead.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '300s';
SET LOCAL idle_in_transaction_session_timeout = '600s';

-- 1) Measure the blast radius before touching anything.
SELECT count(*) AS pre_rows FROM :table WHERE :where_clause \gset
\echo 'pre_rows=':pre_rows

-- 2) Snapshot exactly the rows that are about to change, in this transaction.
DROP TABLE IF EXISTS :snap_table;
CREATE TABLE :snap_table AS SELECT * FROM :table WHERE :where_clause;

-- 3) Guards. psql's \if takes a boolean, not a comparison expression, so each
--    check is evaluated by the server and read back with \gset.
SELECT count(*) AS snap_rows FROM :snap_table \gset

SELECT (:pre_rows = :expected_rows) AS count_ok \gset
\if :count_ok
\else
  \echo 'ABORT: pre_rows(':pre_rows') != expected_rows(':expected_rows') -> ROLLBACK'
  ROLLBACK;
  -- \quit takes no exit status in PostgreSQL 16, so the abort is signalled with
  -- an error raised on purpose: with ON_ERROR_STOP the client exits non-zero and
  -- no caller can mistake a rolled-back repair for a successful one.
  DO $repair_guard$ BEGIN RAISE EXCEPTION 'repair aborted: pre_rows <> expected_rows'; END $repair_guard$;
\endif

SELECT (:snap_rows = :pre_rows) AS snap_ok \gset
\if :snap_ok
\else
  \echo 'ABORT: snapshot rows(':snap_rows') != pre_rows(':pre_rows') -> ROLLBACK'
  ROLLBACK;
  DO $repair_guard$ BEGIN RAISE EXCEPTION 'repair aborted: snapshot rows <> pre_rows'; END $repair_guard$;
\endif

-- 4) Apply the repair.
UPDATE :table SET :set_clause WHERE :where_clause;

-- 5) Reconcile: the predicate must select nothing afterwards, otherwise the
--    repair did not do what was measured in step 1.
SELECT count(*) AS post_rows FROM :table WHERE :where_clause \gset

SELECT (:post_rows = 0) AS clean_ok \gset
\if :clean_ok
\else
  \echo 'ABORT: post_rows(':post_rows') should be 0 after the repair -> ROLLBACK'
  ROLLBACK;
  DO $repair_guard$ BEGIN RAISE EXCEPTION 'repair aborted: post_rows <> 0'; END $repair_guard$;
\endif

-- 6) Retention marker for the 30-day purge job.
COMMENT ON TABLE :snap_table IS 'repair snapshot; drop after 30 days';

COMMIT;
\echo 'COMMIT ok: ':pre_rows' rows repaired'
\echo 'snapshot kept: ':snap_table