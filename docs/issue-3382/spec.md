# Spec: Issue #3382 — D105 第三批 org 域放宽改为复用 UuidPkMigration 声明式迁移器

> 本文件为开发侧落地 Spec，上游权威 Spec 见 Issue #3382 评论「Spec Document」（评级 ready）。
> 目标 / 范围 / 验收与其一致，此处仅记录实现口径差异与补充。

## 目标
- `UuidPkMigration`（src/api/uuid_pk_migration.py）扩展四项**默认关闭**的可选能力：
  1. `sentinel_rewrite_cols`：哨兵列改写 `0`/`'0'`/`NULL` → `''`（双后端、幂等）；
  2. `sqlite_text_affinity_cols`：SQLite 引用列亲和归一为 TEXT（整表重建 + CAST 保值，含 pk_table 自身列，覆盖半迁移态）；
  3. `mysql_col_types`：MySQL 按列目标型放宽（(table, col, target) 显式清单；核心表 org_id 用 TEXT，主键/唯一键成员用 VARCHAR(36)；已是字符串族且长度足够即达标（VARCHAR(36) 目标要求存量 varchar/char 的 CHARACTER_MAXIMUM_LENGTH>=36，TEXT 族无上限）——全新库零改动）；
  4. `destructive_ddl_hook`：危险 DDL 钩子（MySQL MODIFY——含 `mysql_col_types` 显式路径——与 SQLite 引用表 RENAME/DROP 统一过 `db_setup._destructive_ddl` cleanup 门槛；门槛未过返回 False → raise 不盖章；执行异常向上抛出；「已达目标态」错误码返回 True 但不代表列型已变，靠转换后复检列型兜底，不误报成功）。
- 第一/二批调用参数不变，DDL 语句与幂等判据不变（新参数全部默认关闭）；危险 DDL 统一经 `db_setup._destructive_ddl`——该函数是全仓 MODIFY/RENAME/DROP 的唯一入口，未注入钩子时同样回落它（MySQL 与 SQLite 同口径，SQLite 侧另含 `DROP TABLE IF EXISTS <旧表>`），门槛未过即跳过不盖章。
- `db_setup.py` 第三批为**一次声明式 `UuidPkMigration(...)` 调用**（`_uuid_pk_org_domain_migration()` 单一声明点）：删净第三批手写双后端实现（`_normalize_org_domain_text` / `_rebuild_organization_text_pk` / `_widen_mysql_org_ids`）与专属常量（`_ORG_DOMAIN_TEXT_COLS` / `_ORG_SENTINEL_COLS`）；引用列清单收敛为 `_ORG_TEXT_COLS`，MySQL 目标型沿用 `_ORG_MYSQL_TEXT_COLS`；`uuid_pk_migration.py` 模块文档「第三批待做」表述更新。

## 实现口径差异（补充记录）
- **保留目标侧既有口径**（dev-liufei 手写版已验证的行为，不做回退）：MySQL 跨域视图跳过（非 owner 域由 owner 进程转换并盖章）、MODIFY 后逐列复检列型未生效即 raise 不盖章、存量数值 DEFAULT 随 VARCHAR 目标列保留、`202611183007`（SQLite 专用老号，各环境已盖章）继续登记。
- **TEXT 目标列不保留数值 DEFAULT**：MySQL TEXT/BLOB 系列物理上只接受表达式默认值，字面量 `DEFAULT '0'` 报 1101（`_mysql_widen_explicit` 只对 VARCHAR 目标回填存量数值 DEFAULT）。因此 13 张核心表 org_id（TEXT 目标）MODIFY 后存量数值 DEFAULT（如 `invited_by DEFAULT 0`）被丢弃、隐式默认变 NULL——与上游「NOT NULL/数值 DEFAULT 保留」口径的已知偏差，属 MySQL 物理限制而非实现遗漏；哨兵列由 `sentinel_rewrite_cols` 兜底改写，不依赖列默认值。
- **SQLite 幂等判据**：声明可选能力的迁移按 PRAGMA 主键列声明是否为字符串族判定（覆盖 `INTEGER PRIMARY KEY AUTOINCREMENT` 与裸 `INTEGER PRIMARY KEY` 两种存量写法）；未声明可选能力的调用保持 DDL 含 AUTOINCREMENT 判据，行为不变。
- **版本号**：`202611183007`（SQLite 专用）与 `202611190100`（domains mgmt+runtime，`_ORG_TEXT_MIGRATION_VERSION`）均保持原号——迁移台账按版本号判已执行，改号/删号会让已盖章环境永久跳过。

## 范围
- 改：`src/api/uuid_pk_migration.py`、`src/api/db_setup.py`、`src/domains/mgmt/migrations_ddl.py`（删仅被删除函数引用的 `ALTER_ORGANIZATION` / `organization_insert_from`）、`tests/kernel/test_d105_org_domain_text_migration.py`（改驱动声明式对象并补四点能力用例）、`tests/kernel/test_org_id_mysql_widen.py`（真 MySQL 门禁用例改驱动声明式入口）。
- 不改：D105 第一/二批语义与注册版本号；org 域业务规则；全新库 DDL 目标结构。

## 验收
- 老库升级（SQLite）：organization.id/owner_id、org_member/org_invitation 引用列、核心表 org_id 全 TEXT 亲和，存量值 CAST 保值，哨兵 0/'0'/NULL → ''，UNIQUE/表达式默认值/显式索引跨重建不丢。
- 二次启动：零数据写入（total_changes 增量为 0），且不发任何 UPDATE/ALTER——SQLite 的 typeof 混型归一与哨兵改写同 MySQL 一样先 `LIMIT 1` 探测再写；真 MySQL 门禁用例对二次运行断言零 ALTER。
- 全新库：init_database 后迁移三态自检直接返回（新 DDL 已是字符串亲和），零写入。
- 危险 DDL 钩子被拦下 → raise、数据零改动、不盖章；钩子异常向上传播不误报成功（SQLite 与 MySQL 两侧各有用例）；注册链在该异常下不写 `grape_t_schema_migrations`。
- 真 MySQL 1366 复现→转换→写入成功：information_schema 逐列、视图跳过、NOT NULL/数值 DEFAULT 保留、转换后复检；真库验收在 `GRAPE_GATE_TEST=1` 门禁环境执行（CI 无 MySQL 默认跳过）。
- `db_setup.py` 不再有第三批手写实现；现有测试全通过。