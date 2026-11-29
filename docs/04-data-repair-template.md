# 数据修复模板使用说明

模板文件：`scripts/sql/repair_template.sql`；回滚示例：`scripts/sql/repair_rollback_example.sql`。

## 1. 模板强制什么

模板不是"帮你写 UPDATE"的代码片段，而是一个**结构约束**：任何一次修复都必须同时满足下面五条，否则 psql 以非零码退出、修复不生效。

1. **单事务**：整段在 `BEGIN ... COMMIT` 之间；任一守卫失败则 `ROLLBACK`，随后故意 `RAISE EXCEPTION` 让客户端拿到非零退出码。
2. **影响行数核对**：先 `SELECT count(*) ... \gset` 得到 `pre_rows`，与调用方传入的 `expected_rows` 比较；不相等就地回滚。
3. **快照表创建**：`CREATE TABLE _bak_<table>_<date> AS SELECT * FROM <table> WHERE <同样的谓词>`，与修复在同一事务里，因此**快照存在 ⟺ 修复已提交**。
4. **快照行数守卫**：`snap_rows` 必须等于 `pre_rows`，防止"快照建错、修复照做"。
5. **修复后归零校验**：修复后再数一次同一谓词，必须为 0；否则说明修复没有真正覆盖所有目标行。

## 2. 调用方式

```bash
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 \
     -v table=members \
     -v snap_date=20261129 \
     -v expected_rows=833 \
     -v where_clause="substr(id::text,1,2) < '40' AND monthly_fee_cents >= 1000000" \
     -v set_clause="monthly_fee_cents = monthly_fee_cents / 1000" \
     -f scripts/sql/repair_template.sql
```

`where_clause` 与 `set_clause` 是纯文本，可以带空格和任意运算符；参数没传时用模板里的示例默认值（`deleted_at IS NULL AND monthly_fee_cents < 100`），因此**不传参不会空跑**，但也不会误改——默认的 `expected_rows` 是 0，几乎必然触发第一道守卫。

模板里三个 psql 语义陷阱都已处理，改模板时不要退回去：

- `\set` 会**覆盖**命令行 `-v` 的值 → 默认值用 `\if :{?var}\else ... \endif` 包裹，只填空缺。
- `\if` 只接受布尔值，不认 `1234 != 999999` → 比较交给服务器：`SELECT (:pre_rows = :expected_rows) AS ok \gset`，再 `\if :ok`。
- 变量名贪婪匹配 → `_bak_:table_:snap_date` 会去找名为 `table_` 的变量；快照名改由 SQL 拼：`SELECT format('_bak_%s_%s', :'table', :'snap_date') AS snap_table \gset`。

## 3. 快照保留与清理

- 保留期 30 天，写进表注释：`COMMENT ON TABLE _bak_... IS 'repair snapshot; drop after 30 days'`。
- 清理作业靠注释发现目标，不维护硬编码清单：
  ```sql
  SELECT c.oid::regclass
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'public'
    AND c.relname LIKE '\_bak\_%'
    AND obj_description(c.oid, 'pg_class') LIKE 'repair snapshot%'
    AND c.relname ~ ('_bak_\w+_' || to_char(now() - interval '30 days', 'YYYYMMDD'));
  ```
- 快照表不建索引、不加约束：它是冷数据，建索引只会让快照创建变慢、并在保留期内占更多空间。

## 4. 回滚（撤销一次已提交的修复）

`scripts/sql/repair_rollback_example.sql` 从快照按主键逐行还原：

```sql
BEGIN;
SET LOCAL lock_timeout = '5s';
UPDATE members m
   SET monthly_fee_cents = b.monthly_fee_cents
  FROM _bak_members_20261129 b
 WHERE m.id = b.id;
COMMIT;
```

这条路径在场景 B 里被实测过：撤销之后受影响子集的指纹与故障态完全一致（见 `reports/scenario_b/scenario_b.json` 的 `undo_restores_fault_state: true`）。

## 5. 什么时候不能用模板

模板只适用于**可重算**的修复。以下三种情况必须走 PITR：

- 修复需要另一张表的历史值，而那行已经被覆盖；
- 原始值不可逆（截断、四舍五入、单位混用后无法还原）；
- 受影响行数超过快照表的容量预算（此时快照本身会拖垮事务）。
