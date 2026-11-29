# 数据库变更回滚预案

一套可执行的数据库变更回滚预案：迁移分类规则、destructive 迁移前的备份与时间点记录、时间点恢复（PITR）手册、事务内数据修复模板，以及三个在本地 PostgreSQL 16 上真跑过的演练场景。

订单 `S4-GO-015`。所有数据均为虚构；连接参数只从环境变量读取，仓库内不含任何凭据。

## 目录

```
docs/
  01-migration-classification.md   三类迁移的判定标准、处置路径、示例脚本
  02-rollback-runbook.md           PITR 执行手册：恢复目标、归档覆盖、切换判据
  03-scenarios.md                  三个演练场景的实测记录与耗时
  04-data-repair-template.md       修复模板的五条强制约束与用法
  05-forbidden-practices.md        禁止项 ≥3 条 + 违反处理流程
  checks/                          分类检查、迁移演练的原始命令输出
migrations/versions/               迁移示例（3 reversible / 2 expand / 1 destructive）
fixtures/migrations/               故意做坏的演练迁移，仅用于复现故障
scripts/
  check_migration_headers.py       迁移分类的 CI 校验
  preflight_backup.py              发布前备份 + 恢复验证 + 时间点记录
  pitr_restore.py                  时间点恢复到独立端口的临时库
  scenario_a_dropped_column.py      场景 A：destructive 删列 → PITR
  scenario_b_bad_conversion.py      场景 B：值被覆盖 → 事务内修复
  scenario_c_interrupted_expand.py  场景 C：迁移被中断 → resume / 重跑
  sql/repair_template.sql          数据修复模板（BEGIN / 行数核对 / 快照 / COMMIT）
  sql/repair_rollback_example.sql  从快照撤销一次已提交的修复
  seed/                            虚构种子数据
reports/scenario_{a,b,c}/          三个场景的原始日志与结构化结果
```

## 三条结论

1. **分类决定处置路径，不决定的话就会选错**：reversible 直接降级（≤5 分钟）；expand 保留结构、回滚应用（≤15 分钟）；destructive 禁止降级，只能 PITR 或数据修复（≤30 分钟）。
2. **恢复必须有锚点**：PITR 用 LSN + 行数指纹，数据修复用受影响子集的哈希，中断迁移用 `alembic_version` 与索引有效性。没有锚点的"看起来正常"不算恢复。
3. **演练过才算预案**：三个场景全部真跑，耗时与判据在 docs/03 里，原始输出在 reports/ 下。

## 快速上手

```bash
# 1) 校验所有迁移都标了分类
python scripts/check_migration_headers.py

# 2) destructive 发布前：备份 + 恢复验证 + 记录恢复目标
python scripts/preflight_backup.py --release 2026-12-01

# 3) 出事：恢复到 manifest 记录的 LSN（独立端口，不动主库）
python scripts/pitr_restore.py --manifest backups/2026-12-01/manifest.json \
       --target-lsn 0/60000000 --report reports/pitr.json

# 4) 值被覆盖且可重算：事务内修复，先核对行数
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -v table=members \
     -v snap_date=20261129 -v expected_rows=833 \
     -v where_clause="monthly_fee_cents >= 1000000" \
     -v set_clause="monthly_fee_cents = monthly_fee_cents / 1000" \
     -f scripts/sql/repair_template.sql
```

## 环境变量

```
DATABASE_URL          应用与迁移连接串
PGBIN                 PostgreSQL 16 bin 目录
LAB_ROOT              演练集群与归档所在目录
PGHOST / PGPORT / PGUSER
RESTORE_PORT          恢复库端口（独立于主库）
```

## 实测环境

PostgreSQL 16.4、Alembic 1.13.3、Python 3.11，Windows。演练数据 100 组织 / 12 站点 / 5000 会员 / 800 资源位。耗时摘要：发布前备份 + 恢复验证 43.111 s，PITR 5.306 s，修复 833 行 0.162 s，中断迁移 resume 7.818 s。完整输出见 `reports/`。