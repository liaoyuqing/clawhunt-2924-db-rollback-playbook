# 实操环境与命令输出

本文件记录三份可复查的证据：运行环境、分类检查的完整输出、以及三个场景的命令输出位置与摘要。原始日志原样保留在 `reports/scenario_{a,b,c}/`。

## 1. 运行环境

```
$ psql -c "SELECT version()"
PostgreSQL 16.4, compiled by Visual C++ build 1940, 64-bit
$ psql -c "SHOW wal_level"
replica
$ psql -c "SHOW archive_mode"
on
$ python -c "import sys, alembic, sqlalchemy, psycopg; ..."
python 3.11.9
alembic 1.13.3
sqlalchemy 2.0.36
psycopg 3.2.3
```

集群由 `scripts/lab_bootstrap.py` 用 `initdb` 建在 `LAB_ROOT` 下，主库端口与恢复库端口都来自环境变量（`PGPORT` / `RESTORE_PORT`）。归档用 `archive_command` 把 WAL 段落到 `LAB_ROOT/wal_archive`，恢复用对应的 `restore_command`。

## 2. 迁移分类检查

```bash
python scripts/check_migration_headers.py --json docs/checks/classification.json
```

完整输出见 `docs/checks/classification.txt`：

```
revision                          class         owner         downgrade
------------------------------------------------------------------------------
0001_reversible_init              reversible    db-platform   present   OK
0002_expand_fee_cents             expand        db-platform   present   OK
0003_destructive_drop_legacy_fee  destructive   db-platform   raises    OK
0004_expand_resource_listings     expand        db-platform   present   OK
0005_sites_table                  reversible    db-platform   present   OK
0006_reversible_change_log        reversible    db-platform   present   OK

revisions: 6   reversible: 3   expand: 2   destructive: 1
result: PASS
```

退出码 0。三类的分布正好覆盖真实迁移链的形状：多数可降级、少数只做加法、只有一条删列。

## 3. 场景 A：删列 → PITR

```bash
python scripts/scenario_a_dropped_column.py
```

| 阶段 | 耗时 | 预算 |
|---|---|---|
| 建集群 + 迁移到 head | 4.117 s | 300 s |
| 灌种子 | 0.425 s | — |
| 发布前备份 + 恢复验证 | 43.111 s | 1800 s |
| 故障发布 | 2.101 s | — |
| 发布后写入 | 0.564 s | — |
| 导出 journal | 0.174 s | — |
| PITR | 5.306 s | 1800 s |
| 核对 | 0.760 s | — |
| 重放 + 切换 | 1.241 s | 900 s |

关键输出（`reports/scenario_a/run.log` 摘录）：

```
recovery target: lsn=0/60000000 time=2026-11-29 ...
PITR seconds               : 5.306 (budget 1800)
switch seconds             : 1.241 (budget 900)
replayed writes            : 12
result                     : PASS
```

恢复后 `alembic_version = 0006_reversible_change_log`，行数与基线逐表相等，`email` 列恢复，重放 12 条停机窗口写入后 `members = 5012`。结构化结果：`reports/scenario_a/scenario_a.json`；恢复阶段明细：`reports/scenario_a/pitr.json`；备份清单：`reports/scenario_a/manifest.json`。

## 4. 场景 B：值被覆盖 → 事务内修复

```bash
python scripts/scenario_b_bad_conversion.py
```

关键输出（`reports/scenario_b/run.log` 摘要）：

```
affected rows                : 833
MRR ratio after/before       : 251.761
exact inverse possible       : True
dry run rolled back          : True
dry run left no snapshot     : True
repair rc                    : 0
repair == pre-release hash   : True
snapshot rows                : 833
retention job sees           : 1
undo restores fault state    : True
result                       : PASS
```

用错期望值的 dry run（`reports/scenario_b/dryrun_wrong_expectation.log` 全文）：

```
== repair session ==
table=members snapshot=_bak_members_20261129 expected_rows=840
BEGIN
SET
SET
SET
pre_rows=833
DROP TABLE
SELECT 833
ABORT: pre_rows(833) != expected_rows(840) -> ROLLBACK
ROLLBACK
psql:.../repair_template.sql:94: ERROR:  repair aborted: pre_rows <> expected_rows
CONTEXT:  PL/pgSQL function inline_code_block line 1 at RAISE
```

正式修复（`reports/scenario_b/repair_run.log` 全文）：

```
== repair session ==
table=members snapshot=_bak_members_20261129 expected_rows=833
BEGIN
SET
SET
SET
pre_rows=833
DROP TABLE
SELECT 833
UPDATE 833
COMMENT
COMMIT
COMMIT ok: 833 rows repaired
snapshot kept: _bak_members_20261129
```

耗时：故障发布 1.195 s、测量 0.231 s、dry run 0.130 s、正式修复 0.162 s、快照核验 0.884 s、撤销演练 0.563 s。

## 5. 场景 C：迁移被中断 → resume / 重跑

```bash
python scripts/scenario_c_interrupted_expand.py
```

关键输出（`reports/scenario_c/run.log` 摘要）：

```
split release: column survives kill   : True
split release: index never built      : True
split release: resume rc              : 0
split release: index valid after      : True
txn release: rolled back on kill      : True
txn release: retry rc                 : 0
result                                : PASS
```

耗时：C1 setup 6.192 s / kill 4.807 s / resume 7.818 s；C2 setup 5.331 s / kill 4.757 s / retry 16.934 s。结构化结果：`reports/scenario_c/scenario_c.json`；两次重跑的命令输出：`reports/scenario_c/variant1_resume.log`、`variant2_retry.log`。

## 6. 证据可复查性说明

- 三个场景都由同一个入口 `scripts/drill_common.py:fresh_lab()` 重置集群与时间线，重复运行得到同样的判定，不是一次性手工操作。
- 日志里的连接地址被 `scripts/scrub_reports.py` 统一替换为 `<PGHOST>`，仓库内不留任何具体地址；`--check` 模式在 CI 里可以拒绝带地址的日志入库。
- 所有 SQL 通过 ASCII 临时路径交给 psql，避免日志里出现不可读的编码残留；证据文件里替换字符（U+FFFD）数量为 0。
