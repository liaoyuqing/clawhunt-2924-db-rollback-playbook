# 迁移分类与回滚处置路径

本文档定义迁移的三条分类线，以及每一条在出事之后的唯一处置路径。分类不是文档习惯，而是代码里的字段：每个 revision 头部都必须有 `rollback-class`、`rollback-owner`、`rollback-note` 三个字段，由 `scripts/check_migration_headers.py` 强制校验，缺字段或与代码矛盾即判失败。

## 1. 三类迁移

| 分类 | 判定标准 | 首选回滚动作 | downgrade() 要求 | 恢复时间目标 |
|---|---|---|---|---|
| **reversible** | 只涉及新增对象，或删除的对象没有读写方；downgrade 能精确还原 | 直接 downgrade，必要时先回滚应用版本 | 必须实现且不得 raise | ≤ 5 分钟 |
| **expand** | 只做加法（加列、加表、加索引），旧代码路径仍然可读；新对象尚无人依赖 | **保留结构，回滚应用**；downgrade 仅用于绿地环境 | 可存在，也可以在 note 里写明为何拒绝 | ≤ 15 分钟 |
| **destructive** | 删列、删表、改类型、覆盖写、不可逆的单位换算 | **禁止降级**，只能走备份恢复或数据修复 | **必须 raise**，并在异常文案里指向 runbook | ≤ 30 分钟（PITR）/ ≤ 15 分钟（切换） |

三类之间可以转换，但只能由 expand 向 destructive 单向演进：一个 expand 迁移在上线若干版本、确认没有旧读者之后，另起一个 destructive 迁移清理旧列。本仓库的 0002 → 0003 就是这条路径：0002 加 `monthly_fee_cents` 并保留 `monthly_fee_usd`，0003 回填完成后才删旧列。

## 2. 每类的处置路径

### 2.1 reversible

1. 停写：应用侧把该表的写入开关关掉（或整体切只读）。
2. 记录当前位置：`SELECT version_num FROM alembic_version;`，写进故障单。
3. `alembic downgrade <上一版本>`。
4. 校验：目标对象是否真的消失、行数是否与降级前一致。
5. 恢复写入。

示例（`migrations/versions/0005_sites_table.py`、`0006_reversible_change_log.py`）：

```python
def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_change_log_created_at")
    op.drop_index("ix_change_log_table_seq", table_name="change_log")
    op.drop_table("change_log")
```

降级会丢数据，所以只允许在"该表上线后还没有任何业务写入"这一前提下执行；`rollback-note` 里必须写明这个前提。

### 2.2 expand

1. 不停写，直接回滚应用版本。新加的列/表/索引对旧代码是透明的。
2. 保留结构：下一次发布可以复用，避免"删了又加"的抖动。
3. 只有在绿地环境或结构本身写错时，才执行 downgrade。
4. 若该 expand 曾进入 autocommit_block（例如 `CREATE INDEX CONCURRENTLY`）并且被中断，先按 docs/03 场景 C 的 resume 路径处理，再谈回滚。

示例（`migrations/versions/0002_expand_fee_cents_and_lookup_index.py`）：

```python
def upgrade() -> None:
    op.add_column("members", sa.Column("monthly_fee_cents", sa.BigInteger()))
    op.execute(
        "CREATE INDEX ix_members_org_active ON members (org_id) "
        "WHERE deleted_at IS NULL"
    )

def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_members_org_active")
    op.drop_column("members", "monthly_fee_cents")
```

### 2.3 destructive

destructive 迁移**上线之前**必须先完成三步，缺一步不许执行：

```bash
# 1) 备份 + 可恢复性验证（脚本自身会在失败时 exit 2，非零即禁止发版）
python scripts/preflight_backup.py --release <发布标签>

# 2) 记录恢复目标（脚本已写进 manifest：recovery_target_lsn / time / timeline）
#    位置：$LAB_ROOT/backups/<发布标签>/manifest.json

# 3) 归档必须覆盖到恢复目标之后，否则 PITR 会停在 "recovery ended before
#    configured recovery target was reached"（脚本已内置等待）
```

出事之后的处置路径只有两条，且都要先止血：

- **结构错了 / 值被覆盖且可重算** → 走数据修复模板（docs/04），事务内完成，快照留存 30 天。
- **值被覆盖且不可重算** → 走 PITR（docs/02），恢复到 manifest 记录的 LSN，再把停机窗口内被捕获的写操作重放进恢复库。

示例迁移（`migrations/versions/0003_destructive_drop_legacy_fee_columns.py`）：先回填、再断言回填完整、最后删列；downgrade 直接 raise：

```python
def upgrade() -> None:
    op.execute(
        "UPDATE members SET monthly_fee_cents = ROUND(monthly_fee_usd * 100)::bigint "
        "WHERE monthly_fee_cents IS NULL"
    )
    op.execute(
        "DO $$ DECLARE missing bigint; "
        "BEGIN SELECT count(*) INTO missing FROM members WHERE monthly_fee_cents IS NULL; "
        "IF missing > 0 THEN RAISE EXCEPTION 'backfill incomplete: % rows', missing; END IF; END $$;"
    )
    op.alter_column("members", "monthly_fee_cents", nullable=False)
    op.drop_column("members", "legacy_plan_code")
    op.drop_column("members", "monthly_fee_usd")

def downgrade() -> None:
    raise RuntimeError(
        "0003 is destructive and has no in-place downgrade. Follow docs/02-rollback-runbook.md"
    )
```

## 3. 判定流程（上线前评审用）

1. 这条迁移会删除或覆盖任何已有的列/行吗？
   - 不会 → 继续问 2
   - 会 → **destructive**，走 2.3 的三步前置
2. 旧版本应用代码在迁移执行后仍能正常读写吗？
   - 能 → **expand**
   - 不能（例如新列 NOT NULL 且旧代码不写它）→ **destructive**（视同破坏兼容）
3. 新对象是否已有读写方？
   - 没有，且 downgrade 可精确还原 → **reversible**
   - 已经有读写方 → **expand**（结构留着，回滚应用）

## 4. 分类的执行保障

- `scripts/check_migration_headers.py` 在 CI 里跑，缺字段、未知分类、reversible 却 raise、destructive 却有可用 downgrade，四种情况全部判失败。
- 分类结果落在 `docs/checks/classification.json`，作为发布评审的附件。
- 单个 revision 的 `rollback-owner` 必须是一个具体值班组，不能写 "team" 这类无法派单的值。

实测输出见 `docs/checks/classification.txt` 与 `docs/checks/classification.json`。
