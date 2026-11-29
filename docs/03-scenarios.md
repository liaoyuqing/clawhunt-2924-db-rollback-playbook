# 三个场景的实操记录

三个场景都在本地 PostgreSQL 16.4 上真跑，日志原样留在 `reports/scenario_{a,b,c}/`，结构化结果是对应的 `scenario_*.json`。下面每节给的是"故障形状 → 处置路径 → 实测证据 → 这条路径的边界"。

环境：Windows，PostgreSQL 16.4（`wal_level=replica`、`archive_mode=on`、`archive_timeout=30s`），Alembic 1.13.3，Python 3.11。所有数据是虚构的（`测试联系人NNNN`、`memberNNNN@example.invalid`）。集群位置、端口全部来自环境变量，仓库里不写死。

---

## 场景 A：destructive 迁移删了一列，且该列还在被读写

**故障形状** `fixtures/migrations/scenario_a/9001_drill_drop_contact_email.py` 直接 `DROP COLUMN members.email`。应用仍在 `SELECT email`，发布后立刻炸：

```
psql:...:2: ERROR:  column "email" does not exist
SQLSTATE 42703
```

这条迁移的 downgrade 也 raise（删掉的列没有值可还原），所以结构降级不是选项。

**处置路径** docs/02 的 PITR：恢复目标取"备份完成之后、发布之前"的 LSN，恢复库跑在独立端口，核对行数后重放停机窗口内被 `change_log` 捕获的写入，最后切换。

| 阶段 | 实测耗时 | 预算 |
|---|---|---|
| 建实验集群 + `alembic upgrade head` | 4.117 s | 300 s |
| 灌种子数据 | 0.425 s | — |
| 发布前备份 + 恢复验证 | **43.111 s** | 1800 s |
| 执行故障发布 | 2.101 s | — |
| 发布后写入（12 会员 + 12 条 journal） | 0.564 s | — |
| 导出 journal | 0.174 s | — |
| **PITR 到发布前目标** | **5.306 s** | 1800 s |
| 核对恢复库 vs 基线 | 0.760 s | — |
| 重放 + 切换校验 | **1.241 s** | 900 s |

结果 (`reports/scenario_a/scenario_a.json`)：

- `recovery_target_lsn = 0/60000000`（备份完成、发布之前取的 LSN；备份开始前的 `0/5DBB7A70` 早于备份 redo 点，不能当目标），恢复实际到达 `0/60000060`，`recovery_ok: true`；
- 恢复库 `alembic_version = 0006_reversible_change_log`，行数 `orgs 100 / sites 12 / members 5000 / resource_listings 800`，与基线逐一相等；
- `emails_not_null = 5000`，`email` 列回来了；
- 重放后 `members = 5012`、`new_members_replayed = 12`、`replayed_fee_cents = 20400`——停机窗口内的合法写入没有丢；
- `reconcile_ok: true`、`switch_within_budget: true`。

**边界**：PITR 只能恢复到"备份覆盖得到"的点。恢复目标早于备份的 redo 点会直接失败（`FATAL: could not locate required checkpoint record`），这就是 manifest 里记 `lsn_after_backup` 而不是 `lsn_before_backup` 的原因。另外恢复会丢发布后的写入，重放通道必须在止血时就打开，不能等恢复完再想。

---

## 场景 B：expand 迁移把单位换算写错，值被原地覆盖

**故障形状** `fixtures/migrations/scenario_b/9001_drill_bad_conversion.py` 本该 `* 100`，写成 `* 1000`，且只覆盖 `substr(id::text,1,2) < '40' AND monthly_fee_cents >= 1000` 的行。表结构完全没动，所以**降级解决不了**；但换算是精确的，所以**可以精确反算**。

| 指标 | 发布前 | 故障后 | 修复后 |
|---|---|---|---|
| 全表 MRR（分） | 90,618,570 | 22,814,196,246 | 90,618,570 |
| 受影响子集 1223 行指纹 | -39002693246 | 12592894227 | -39002693246 |
| 命中修复谓词的行数 | — | 833 | 0 |

**发现方式**：schema 里没有"单行费用上限"约束，故障是被**总收入告警**抓到的——MRR 变成 251.761 倍，而发布计划里没有任何金额变动。这条写进 `detection` 字段，说明为什么不能只靠行级校验。

**处置路径** docs/04 的修复模板（可重算修复，不需要 PITR）：

1. `affected_rows = 833`，`recomputable_rows = 833`（`(fee/1000)*1000 = fee` 全部成立），`exact_inverse_possible: true`；
2. **先用错的期望值 dry run**：传 `expected_rows=840`，模板第一道守卫拦下 —— `ABORT: pre_rows(833) != expected_rows(840) -> ROLLBACK`，退出码 3，快照未创建，数据逐位未变（`dryrun.rolled_back: true`、`snapshot_absent: true`、`data_unchanged: true`）；
3. **正式修复**：传 `expected_rows=833`，退出码 0，输出 `833 rows repaired`，耗时 0.162 s；
4. **证明修复**：受影响子集指纹回到 `-39002693246`，与发布前完全一致（`repair_reproduces_pre_release_values: true`），全表 MRR 回到 90,618,570；
5. **快照核验**：`_bak_members_20261129` 存在、833 行、11 列（与源表同结构）、行和等于故障态之和；注解为 `repair snapshot; drop after 30 days`，清理作业的发现查询命中 1 张表（`retention_job_sees: 1`）；
6. **撤销演练**：从快照还原后指纹回到 `12592894227`，即故障态（`undo_restores_fault_state: true`），证明快照真的能回退。

证据文件：`reports/scenario_b/run.log`、`dryrun_wrong_expectation.log`、`repair_run.log`、`undo_from_snapshot.sql`、`undo_run.log`。

**边界**：这条路径只对**可重算**的覆盖写成立。若故障是截断（`trunc(fee/100)`）、四舍五入或单位混用导致原值不可逆，就只能走场景 A 的 PITR——模板里的 `recomputable_rows` 计数就是为了在上线前把这条判据量化出来。

---

## 场景 C：expand 迁移跑到一半被 kill

**故障形状** 长迁移被发布系统/运维中断（`pg_terminate_backend`）。这时要看两件事：结构是否半成品、`alembic_version` 是否还指着上一版。

### C1：含 autocommit_block 的 expand（`fixtures/migrations/scenario_c_autocommit/9001_drill_autocommit.py`）

迁移先 `ADD COLUMN IF NOT EXISTS match_score`（事务内），再进 `autocommit_block()` 里 `pg_sleep(6)` + `CREATE INDEX CONCURRENTLY IF NOT EXISTS`。`CREATE INDEX CONCURRENTLY` 不能进事务，这段天然不可回滚。

在 `pg_sleep` 期间杀掉后端（pid 2804，`alembic_rc = 1`）后：

| 观测点 | 中断后 | resume 后 |
|---|---|---|
| `alembic_version` | `0006_reversible_change_log`（没进） | `9001_drill_autocommit` |
| `match_score` 列 | **存在** | 存在 |
| 索引是否存在 | **不存在** | 存在 |
| `pg_index.indisvalid` | — | `true` |

`half_applied: true`、`index_never_built: true`。**处置**：不要手工补 DDL，直接 resume —— 迁移本身写成幂等（`IF NOT EXISTS`），重跑同一 revision，rc=0，索引建完且有效。这正是 expand 迁移必须写幂等的原因。

### C2：纯事务 expand（`fixtures/migrations/scenario_c_txn/9001_drill_transactional.py`）

同样的语句全部在 revision 事务里（`ADD COLUMN` + `pg_sleep(15)` + `CREATE INDEX`）。同样在中途杀掉后端（pid 44740，`alembic_rc = 1`）后：

- `match_score` 列**不存在**、索引**不存在**、`alembic_version` 仍是 `0006_reversible_change_log`；
- `fully_rolled_back: true` —— PostgreSQL 把整个 revision 原子回滚了；
- 重跑同一 revision，rc=0，列与有效索引都到位。

**结论**：迁移要不要"可 resume"，取决于它有没有非事务段。有 `CREATE INDEX CONCURRENTLY` / `VACUUM` 这类语句时，必须同时满足"每步幂等 + 可重复执行"，中断后的唯一动作是重跑；纯事务迁移中断后是干净的，直接重跑即可。

各阶段耗时（`reports/scenario_c/scenario_c.json`）：C1 setup 6.192 s / kill 4.807 s / resume 7.818 s；C2 setup 5.331 s / kill 4.757 s / retry 16.934 s。

---

## 三个场景共同证明的事

1. **先分类，再动手**：A 只能 PITR（不可逆 + 结构变更），B 只能数据修复（结构没变 + 可重算），C 只能 resume（不可回滚的非事务段）。三类走三条不同的路，选错就是二次事故。
2. **恢复必须有可验证的锚点**：A 用 LSN、B 用行指纹与 MRR、C 用 `alembic_version` + 列/索引存在性。没有锚点的"看起来好了"不算恢复成功。
3. **所有耗时都在预算内**：PITR 5.306 s（预算 1800 s）、切换 1.241 s（预算 900 s）、备份 43.111 s。预算是按"30 分钟 / 15 分钟"的对外承诺倒推的，本机数据量小，所以数字远低于上限；真正有意义的是**流程每一步都有计时和判据**。