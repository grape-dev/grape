# Plan: Issue #3382

> 基线：`dev-liufei`（PR #1801 原基于已归档的 `local-liufei`，按 QA 复审意见重挂基线并做「声明式收敛」而非替换）。

## 设计决策
| 决策 | 选择 | 理由 |
|---|---|---|
| 四能力载体 | `UuidPkMigration.__init__` 新增 4 个可选参数（默认 `()`/`None`） | 前两批调用点零改动即保证行为不变；单一实现收敛 |
| 测试 seam | `run(conn=None)` 可选连接参数（默认仍取 session_manager.db） | 手写实现收 `conn` 的测试口径可直接迁移；生产调用不变 |
| pk_table 自身的亲和列 | 引用列归一循环不豁免 pk_table（首跑会二次重建 organization，表极小） | 覆盖「pk 已迁移但引用列半迁移」的滚动升级中间态，避免死角 |
| SQLite PK 幂等判据 | 声明可选能力的迁移按 PRAGMA 主键列声明是否字符串族判定；未声明可选能力的调用保持 DDL 含 AUTOINCREMENT 判据 | 声明可选能力的迁移兼容 `INTEGER PRIMARY KEY AUTOINCREMENT` 与裸 `INTEGER PRIMARY KEY` 两种存量写法；旧调用语义不变 |
| MySQL 列型达标判据 | 字符串族且长度达标（VARCHAR(N) 目标要求存量 varchar/char 长度>=N；TEXT 目标任意字符串族即达标，不强转 TEXT→VARCHAR） | 防 UUID 静默截断；全新库 MySQL 上组织域目标列不强转过 |
| 二次启动零写 | SQLite 的 typeof 归一与哨兵改写先 `LIMIT 1` 探测再 UPDATE | 无匹配行的 UPDATE 不增 total_changes，只有探测才能保证「二次启动不发写语句」 |
| MySQL 哨兵 SQL | `col='0' OR col IS NULL`，禁 `col=0` | TEXT/VARCHAR 列与 0 数值比较会把非数字串强转 0 误匹配（root-cause，TestNoZeroSentinelLiterals 锁定） |
| SQLite 哨兵 SQL | 追加 `OR col IS NULL` | 上游 Spec 明确 NULL → ''；TEXT 亲和无强转误匹配问题 |
| 危险 DDL | 单一入口 `_dangerous_ddl`：`destructive_ddl_hook` 为 None 时回落 `db_setup._destructive_ddl`（MySQL MODIFY 与 SQLite RENAME/DROP 同口径） | 危险 DDL 在全仓只有这一个门槛入口，两批 DDL 语句与幂等判据不变 |
| `mysql_col_types` 含 id 覆盖 | 有 (pk_table,"id") 覆盖时跳过旧 varchar>=36 强制检查 | 旧检查会把全新库 TEXT 主键强转 VARCHAR，破坏幂等零改动 |
| 两个版本号并存 | `202611183007`（SQLite 专用）与 `202611190100`（mgmt+runtime）均保留 | 迁移台账按版本号判已执行，改号/删号会让已盖章环境永久跳过 |

## 实现路径（TDD 红→绿）
1. **红**：重写 `tests/kernel/test_d105_org_domain_text_migration.py`——驱动 `_uuid_pk_org_domain_migration()`（db_setup 声明式工厂）+ 新参数默认关闭 + 钩子拦截/异常 + NULL 哨兵 + 幂等（total_changes）+ 目标侧回归锚点（视图跳过/门槛拦截先于 DDL/注册链不盖章）；`test_org_id_mysql_widen.py` 门禁用例改驱动声明式入口。
2. **绿（迁移器）**：`src/api/uuid_pk_migration.py` 扩展四参数与执行分支；模块文档更新。
3. **绿（声明式接入）**：`db_setup.py` 新增 `_uuid_pk_org_domain_migration()` 单一声明点；`202611183007` 与 `202611190100` 两个登记迁移改调同一对象（前者 MySQL 直接返回，保留 SQLite 专用语义）；删 `_ORG_DOMAIN_TEXT_COLS`/`_ORG_SENTINEL_COLS`/`_rebuild_organization_text_pk`/`_normalize_org_domain_text`/`_widen_mysql_org_ids`；`_ORG_TEXT_COLS` 承接引用列清单；`migrations_ddl.py` 删仅被其引用的 `ALTER_ORGANIZATION`/`organization_insert_from`。
4. 回归：d105/迁移守卫/账号域迁移相关测试文件全绿。

## 风险
- 重构迁移器影响前两批：新参数默认关闭 + 前两批测试回归（test_schema_fk_type_invariant 等）。
- MySQL 大表 MODIFY 锁写：保留启动期执行与日志口径（同手写版）。
- 钩子返回值不等于列型已变：MySQL 转换后逐列复检列型，未达标 raise 不盖章；`_org_columns_not_text` 全量复检作为第二道闸。