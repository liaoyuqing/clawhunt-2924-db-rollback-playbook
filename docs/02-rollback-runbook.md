# 回滚执行手册（PITR + 切换）

本手册覆盖 destructive 迁移出事后的唯一恢复路径：用发布前的物理备份 + WAL 归档，把数据库恢复到"发布前那一刻"，再把停机窗口内被捕获的写入重放进去。

## 1. 恢复目标的三个量

恢复不是"恢复到昨天半夜"，而是恢复到一个可以证明的时间点。发布前的前置脚本会把这四个值写进 `manifest.json`：

| 字段 | 含义 | 为什么必须记 |
|---|---|---|
| `lsn_before_backup` | 备份开始前的 WAL 位置 | 证明备份确实在发布之前 |
| `lsn_after_backup` | **备份完成之后、发布之前**的 WAL 位置 | 恢复目标必须落在这里 |
| `recovery_target_lsn` | 实际使用的恢复目标 | 与上一行相同，单独存一份便于审计 |
| `recovery_target_time_utc` | 同一刻的 UTC 时间 | 人工核对时间线时用 |
| `timeline_id` | 备份所属时间线 | 恢复时必须锁死，否则会跟随归档里最新的时间线跑 |

**关键规则：恢复目标不能早于备份的 redo 点。** PostgreSQL 备份里没有备份开始之前的 WAL，所以"备份前一刻的 LSN"是取不到的，恢复会直接报：

```
LOG:  invalid checkpoint record
FATAL:  could not locate required checkpoint record
```

正确的取法是"备份完成之后、发布动作之前"。这个点对回滚来说等价于发布前，因为发布本身还没写任何东西。

## 2. 归档覆盖检查

恢复只能重放已归档的 WAL。目标 LSN 恰好落在段边界上时，**下一段**也必须归档到位，否则恢复停在：

```
FATAL:  recovery ended before configured recovery target was reached
```

`scripts/lib/lab.py:ensure_archived_through()` 的做法是：算出目标所在的段号，强制 `pg_switch_wal()` 直到**段号更大**的那一段出现在 `pg_stat_archiver.last_archived_wal` 里，最多等 300 秒。实测一次预检备份里这一步用了 0.33 秒、切换 1 次。

## 3. 执行步骤

```bash
# 0) 止血：应用切只读，写入走捕获通道（见第 4 节）
# 1) 恢复（默认读 manifest 里的 recovery_target_lsn）
python scripts/pitr_restore.py --manifest reports/scenario_a/manifest.json \
       --target-lsn <manifest 里的 recovery_target_lsn> \
       --report reports/scenario_a/pitr.json

# 2) 核对：恢复库与发布前的行数指纹必须一致
#    脚本已经把 row_counts_at_target 写进 pitr.json

# 3) 重放捕获的写入（见第 4 节）

# 4) 切换：应用指向恢复库，写入重新打开
```

恢复库跑在独立端口（`RESTORE_PORT`，默认 5433），主库全程不被触碰。脚本分阶段计时并和预算比较：PITR 阶段 1800 秒、切换阶段 900 秒，超预算会在报告里标 `within_budget: false`。

## 4. 停机窗口内的写入怎么办

恢复会把数据库退回到发布前，**发布之后产生的合法写入会一起消失**。所以止血的第一步不是停写，而是：

1. 应用侧把写入改成"先写 `change_log`，再尝试写业务表"（本仓库的 `change_log` 表就是为此存在）。
2. 导出这些写入：`reports/scenario_a/export_journal.sql` 是一个 `\copy` 模板。
3. 恢复完成后，在一个事务里把 journal 重放进恢复库：`reports/scenario_a/replay_capture.sql`。

重放脚本用 `ON CONFLICT (id) DO NOTHING` 保证幂等，因此重放可以在核对失败后安全地再执行一次。

## 5. 恢复失败的判据

以下任一条成立即视为恢复失败，禁止切换：

- `pitr.json` 里 `recovery_ok` 为 false；
- `target_reached.reached` 为 false（说明 `pg_last_wal_replay_lsn` 没到目标）；
- `row_counts_at_target` 与 manifest 的 `source_fingerprint` 行数不一致；
- `alembic_version_at_target` 不等于发布前的版本号（说明恢复点越过了发布）。

## 6. 实测数据（本地 PostgreSQL 16.4，2026-11-29）

| 阶段 | 实测 | 预算 | 结果 |
|---|---|---|---|
| 预检备份 + 恢复验证 | 43.111 s | 1800 s | 通过 |
| PITR（解包 + 重放 + 提升） | 5.306 s | 1800 s | 通过 |
| 核对恢复库 vs 基线 | 0.760 s | — | 行数完全一致 |
| 重放捕获写入 + 切换校验 | 1.241 s | 900 s | 通过 |

完整命令输出见 `reports/scenario_a/run.log`，结构化结果见 `reports/scenario_a/scenario_a.json`，恢复阶段明细见 `reports/scenario_a/pitr.json`。