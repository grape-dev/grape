# Issue #8322 托管修复统一权限/状态事实源与串行审计

## 目标

修复一键修复托管频繁失败与后台 webhook 对齐死循环，统一权限判定、托管归属事实、修复顺序与审计串行化。全程零 DDL。

## 实现范围

- `hosting_permission.can_repair_hosting`（独立模块，从 `repo_ownership` 拆出）：统一三入口权限矩阵（托管人本人、组织 owner/admin 且上游仓库管理员、个人组织 owner、无组织无托管孤儿显式认领）；上游探测三态 `allowed/denied/unknown`，带短 TTL 缓存与 single-flight。
- 模块边界（A8）：托管权限矩阵/上游探测/缓存拆至 `mgmt/user/hosting_permission.py`；修复入口预检与错误映射拆至 `mgmt/user/hosting_repair.py`；webhook 对齐租约/冷却与组织归属预取拆至 `mgmt/user/hosting_alignment.py`；路由仅保留参数解析与 HTTP 映射，旧导出入口保留兼容。
- 四个 provider 适配器实现 `is_upstream_repo_admin`：GitCode `permission=admin` 或 `access_level>=40`；GitHub `admin/owner`（`maintain` 不放行）；GitLab `access_level>=40`；Gitee `admin` 归一 `access_level=50`。权限探测改用保留 HTTP 状态码的 helper：401/403/404 显式 denied，429 限流，5xx/网络 unknown。
- 列表托管资格通过 provider `host_roles`/`admin_roles` 能力派生，不按 provider 字面量分支；`can_host` 保持既有契约（= `is_admin`）不做静默重定义，角色派生结果另放新增字段 `can_host_by_role`（快照 `vcs_role_state=ok` 时按 `host_roles` 派生，且 `vcs_role_at` 必须在 `REPOS_CACHE_TTL=1800s` 内，过期/缺失时间戳一律不放行；快照为空时回退 `is_admin`，denied/unknown/none 不放行）；`is_repo_admin` 为新增字段。
- 修复入口：`webhook/rebuild`、`rehost`、`repair-host` 使用同一权限入口；前端一键修复改为 `webhook/rebuild` → `repair-host`，不再自动调用 `rehost`，修复不会更换托管人；遇到他人托管时提示联系当前托管人处理（不指引页面不存在的认领入口）；`/repos/host` 预检（GitLab 与 v5/GitCode/GitHub）改为调用统一 provider `is_upstream_repo_admin` 端口（旧 provider 桩无该端口时回退既有判定）；`repair_host` 不再写入或删除 `host_user_id`；rehost 显式授权后以 CAS 更新 `host_user_id`（孤儿仓仅空/0 时条件更新）并审计 old/new host；预检不删除本地凭据；`webhook_verified=false` 或 `missing` 非空不返回成功。
- 列表事实：`can_host_by_role`/`is_repo_admin` 由 `user_repos.vcs_role/vcs_role_state/vcs_role_at` 快照派生；`save_user_repos` 保留快照。
- 后台对齐：候选仅处理 `owner_known`（含个人组织 `effective_host_user_id` 派生），批量预取组织映射，排除终态、无主、跨组织；失败/终态不写 `webhook_pending`、`set_host_status(..., touch=False)` 不刷新 `host_updated_at`；仅依据结构化状态码判定 401/403/404 终态；per-repo lease/cooldown 复用 `distributed_locks`。
- 审计：`AuditStore` 与 `mgmt/auth/audit.log_audit` 共用 `mgmt/audit/serial.py` 串行组件与 `kernel/audit/config.py` 重试/退避配置，方言统一走 `get_db_backend()`/实际连接；MySQL 使用 `GET_LOCK('grape_audit:mgmt')`，SQLite 使用 `BEGIN IMMEDIATE`；每次写入重新读取链尾；spool 回放保留原事件时间；显式审计不抑制失败请求级审计；响应体 403/502 按真实失败记账；`repos_rehost_self` 等事件登记进 `EVENT_TYPES`。
- 数值出处（五源依据；保护参数固定为代码命名常量，不读环境变量、不提供 env 覆盖；rationale 见各模块常量注释）：
  - 审计锁/退避：`AUDIT_LOCK_WAIT_SECONDS=3.0`、`AUDIT_RETRY_BACKOFF_BASE_SECONDS=0.05`、`AUDIT_RETRY_BACKOFF_MAX_SECONDS=0.25`（`src/kernel/audit/config.py`）：5 次重试线性退避 50ms→250ms；单次锁等待 3s 与 5 次重试配套，避免 mgmt 请求锁争用下无限挂起。Issue #8322 §4.4/§7 要求控制 `GET_LOCK` 超时与重试上限（项目设计记录 rationale，未指定具体秒数）。
  - 上游权限缓存：`UPSTREAM_ADMIN_CACHE_TTL_SECONDS=60`、`UPSTREAM_ADMIN_CACHE_MAX_ENTRIES=512`、`UPSTREAM_ADMIN_SINGLEFLIGHT_WAIT_SECONDS=5`（`src/domains/mgmt/user/hosting_permission.py`）：短 TTL 限制权限变更陈旧窗口，容量限制缓存无界增长，single-flight 等待限制并发重复探测尾延迟（项目设计记录 rationale）。
  - webhook 对齐租约/冷却：`ALIGN_LEASE_TTL_SECONDS=300`、`ALIGN_COOLDOWN_TTL_SECONDS=900`（`src/domains/mgmt/user/hosting_alignment.py`）：per-repo 租约覆盖单轮对齐执行并阻止并发重复跑；冷却限制失败后上游重试频次（项目设计记录 rationale）。
  - 组织预取/分页：`ORG_PREFETCH_BATCH_SIZE=200`（成员预取按 org_ids/users 各 100 分批，SQLite 变量上限默认 999，厂商文档默认值）：控制单语句参数数量低于 `SQLITE_MAX_VARIABLE_NUMBER=999` 并留余量；`_PAGED_SCAN_SIZE=200`（`src/domains/mgmt/user/hosting_alignment.py`，后台批量扫描单页行数上限，控制单次查询内存与耗时的项目设计记录 rationale）。
  - 托管预检 429 回退 `_vcs_error_map.default_retry_after_seconds()`（既有实现约定，未设置上游 Retry-After 时沿用通用限流默认）；存量回填只接受显式 `--batch-size`（Issue #8322 §9.3 生产写入须显式批次控制，无内置默认）；provider 权限阈值 GitLab/GitCode `>=40`、Gitee `>=50` 来自各厂商权限枚举文档并在 `vcs/gitlab.py`、`vcs/gitcode.py`、`vcs/gitee.py` 命名常量注释中登记（Issue #8322 §4.1.1）。
  - `.env.example` 不新增上述常量变量清单。
- 存量只读 dry-run：`scripts/issue_8322_hosting_dry_run.py` 输出分类统计（个人组织回填候选、evidence 实证回填候选、admin_required 复核、webhook pending/missing、NULL 状态等）、SQL、采集时间与逐行前态快照；`--evidence-json` 接收 4.5 已实证账号映射并生成回填提案；`admin_required` 给出 webhook/secret 校验、`--probe-upstream` 只读上游管理员探测后的重评结论；`unowned` 按 Issue 4.5 映射为 username/nickname/team/unmatched 子类；`--export-dir` 导出 report.json/snapshot_before.json/apply.sql/rollback.sql；复核类行的回填单独列在 `review_backfill_updates` 不混入可执行 `proposed_updates`，无效/被忽略的 evidence 记入 `rejected_evidence`；查询失败记入 `lookup_errors` 并标 `degraded`。批准后分批执行由 `scripts/issue_8322_host_backfill_apply.py` 完成（无 `--approve` 默认 dry-run），只更新空/0 的 `host_user_id`，逐批记录冲突与 rollback SQL，不触碰 host_status/host_updated_at；每批事务异常回滚并关闭游标。
- 并发实证：`tests/mgmt/test_issue_8322_audit_concurrency.py` 以 4 个独立 OS 进程各写 100 条（共 400 条）覆盖 SQLite 与 MySQL（`GRAPE_TEST_MYSQL_DSN`），断言序号连续无重复且链校验通过。

## 零 DDL

未新增/修改/删除业务列，未新增业务表或审计链表，未引入 schema migration。
