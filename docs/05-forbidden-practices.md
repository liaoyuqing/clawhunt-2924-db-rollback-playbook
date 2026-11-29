# 禁止项与违反处理流程

下面每一条都是硬性禁止，不是建议。每条给出：为什么禁、技术上怎么被拦住、违反了怎么处置。值班表与上报链路在 docs/02 的开头。

## P1 禁止手工在生产库执行 DDL

**禁止**：绕过迁移工具，直接对着生产库跑 `ALTER TABLE` / `DROP COLUMN` / `CREATE INDEX`，无论多"紧急"。

**原因**：手工 DDL 不进 `alembic_version`，下一次 `upgrade` 会认为这些变更"没发生"并重放，直接撞 `42701 duplicate_column` 或更糟——在错误的假设上再删一次列。恢复预案里所有锚点都依赖 `alembic_version` 可信（场景 C 就是靠它判断"没进版本"）。

**拦截**：

- 生产库的建表账号与迁移账号分离，值班人员只持有只读账号 + `pg_read_all_data`；
- 迁移在 CI 里跑 `scripts/check_migration_headers.py`，未标注分类的 revision 不允许合并；
- 审计：`pgaudit` 记录所有 DDL，DDL 发生但 `alembic_version` 未变即告警。

**违反时**：立刻冻结后续发布（不是回滚），先做一次 `preflight_backup.py` 取得新锚点，再把手工变更补写成一条迁移并 `alembic stamp` 对齐版本号；然后按 docs/03 场景 C 的方式验证结构与版本一致，才恢复发布。责任人与其主管在故障单里签字确认补写迁移的内容。

## P2 禁止无 WHERE 的 UPDATE / DELETE，以及无 LIMIT 的批量修复

**禁止**：`UPDATE members SET ...;`、`DELETE FROM ...;` 这类整表语句，以及在数据修复里省掉影响行数核对。

**原因**：场景 B 的故障就是"谓词写宽了"——本该只覆盖 833 行，若谓词退化成全表，MRR 会从 9,000 万直接变成 2.2 万亿的同类事故，而快照表会大到拖垮事务。整表 UPDATE 还会持有大量行锁，把写入打停。

**拦截**：

- `script/sql/repair_template.sql` 强制 `expected_rows`，实测不匹配即 `ROLLBACK`（场景 B 的 dry run：`ABORT: pre_rows(833) != expected_rows(840) -> ROLLBACK`，rc=3）；
- 修复脚本一律 `SET LOCAL statement_timeout` + `lock_timeout`，超过 5 秒拿不到锁就放弃，不排队；
- 代码评审规则：任何 `UPDATE`/`DELETE` 没有 `WHERE` 直接拒。

**违反时**：若已执行，先别再用第二条 UPDATE"修回去"——按 docs/04 从快照还原（场景 B 已验证 `undo_restores_fault_state: true`）；没有快照就按场景 A 走 PITR。事后必须补一条 `change_log` 回放校验，确认没有行被静默改写。

## P3 禁止在业务高峰执行长事务迁移

**禁止**：在写入高峰对热点表做 `ALTER TABLE ... ADD COLUMN ... DEFAULT`（PG 11 之前会重写全表）、`CREATE INDEX`（非 CONCURRENTLY）、`VACUUM FULL`、以及任何预期超过 5 分钟的迁移。

**原因**：长事务持有 `ACCESS EXCLUSIVE` 锁，会让所有读写排队，队列在锁释放后继续堆积，形成比迁移本身长得多的停机。本仓库的 expand 迁移刻意把 `CREATE INDEX CONCURRENTLY` 放进 `autocommit_block()`，就是为了不锁表。

**拦截**：

- 发布窗口限定在低峰，且迁移步骤必须声明预估耗时与锁级别；
- 迁移会话设置 `lock_timeout = '5s'`，拿不到锁就失败退出而不是排队；
- 监控 `pg_stat_activity` 里 `wait_event_type = 'Lock'` 的会话数，超过阈值自动 `pg_cancel_backend`。

**违反时**：立即 `pg_cancel_backend` 掉迁移会话（不是 `pg_terminate_backend`，避免留下半成品事务），确认锁队列清空后再按场景 C 判断是 resume 还是重跑；若已造成业务超时，按故障等级 P1 上报并在故障单记录锁等待曲线。

## P4 禁止跳过发布前备份与恢复验证

**禁止**：对 destructive 迁移直接上线，或"备份了但没验证过能恢复"。

**原因**：未验证的备份等于没有备份。本仓库的 `preflight_backup.py` 会把备份真的恢复一遍并比对行数（实测 43.111 s），失败即 `exit 2`，发布流水线据此拦截。

**违反时**：停止发布，补跑 `preflight_backup.py`；若已经上线且出事，只能按最近一次**验证过**的备份恢复，并在故障单明确写出"恢复到 X 时刻，可能丢失 Y 分钟写入"。

## P5 禁止在恢复库上直接对外开放或切换未核对的数据

**禁止**：PITR 恢复完成后不做行数/版本核对就切流量。

**原因**：恢复库可能停在 `recovery ended before configured recovery target was reached`，看起来"起来了"但少了一段 WAL。docs/02 的四条失败判据就是为此存在。

**违反时**：立刻切回原库（原库在恢复期间未被触碰），重做恢复；已写入恢复库的数据用 `change_log` 对账，逐条确认幂等重放。

---

## 违反后的统一处理流程

任何一条被违反，都按下面五步走，不允许跳步：

1. **止血**（≤5 分钟）：冻结写入路径或切只读，打开 `change_log` 捕获，通知值班主管。此时不做任何"修复"动作。
2. **取证**（≤15 分钟）：导出 `alembic_version`、`pg_stat_activity` 快照、当前 LSN（`pg_current_wal_lsn()`）、受影响表的行数与指纹，写进故障单。取证前不许改数据。
3. **定级与选路**（≤10 分钟）：按 docs/01 的三问判定这次违反落在哪一类——结构可降级？值可重算？非事务段是否需要 resume？据此选 docs/02（PITR）、docs/04（修复模板）或 docs/03 场景 C（resume），并写明**为什么排除另外两条**。
4. **执行与验证**：执行必须有人复核，验证必须用第 2 步的同一组锚点比对（行数、指纹、`alembic_version`）。锚点不一致即视为未恢复，回到第 3 步。
5. **复盘**：24 小时内产出复盘，必须回答"哪条禁止项被绕过、拦截机制为什么没生效"，并在两周内补上对应的自动化检查（例如把这次的手工语句写成 `check_migration_headers.py` 的一条新规则）。
