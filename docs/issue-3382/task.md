# Tasks: Issue #3382

- [x] T1 红：重写 tests/kernel/test_d105_org_domain_text_migration.py（声明式驱动 + 四点能力 + 默认关闭 + 钩子拦截/异常 + NULL 哨兵 + 幂等 + 视图跳过/门槛先于 DDL/注册链不盖章）
- [x] T2 绿：uuid_pk_migration.py 四参数扩展（sentinel/sqlite 亲和/mysql 列型/DDL 钩子）+ SQLite PK 幂等判据按列声明 + 模块文档更新
- [x] T3 绿：db_setup.py 声明式单一声明点 `_uuid_pk_org_domain_migration()`；202611183007 / 202611190100 共用；删手写实现与专属常量；migrations_ddl.py 删孤儿常量
- [x] T4 门禁用例：tests/kernel/test_org_id_mysql_widen.py 改驱动声明式入口（GRAPE_GATE_TEST=1 门禁环境执行）
- [x] T5 回归：迁移守卫（track_guard/no_baseline_collision）+ d105 家族 + account-fk + destructive_ddl 测试全绿
- [x] T6 基线重挂：PR base 由 local-liufei 改指 dev-liufei 并补 DCO Signed-off-by
- [x] T7 自审查（5 轴 + pre-pr 增量检查）→ PR 更新 → A2A QA
- [x] T8 复审修复（Standards）：变更注释去外部编号/历史/数量/方位表述，自包含；information_schema 探测抽 `_mysql_table_type`/`_mysql_column_meta` 共用；删二元组游标 `len(row)>1` 兜底
- [x] T9 复审修复（Spec）：危险 DDL 收口单一入口（MySQL 未注入钩子回落 `_destructive_ddl`，`DROP TABLE IF EXISTS` 过钩子）；SQLite 二次启动先探测再写；补 MySQL 二次运行零 ALTER 与钩子异常传播用例
