# Issue #8111 — 方案设计

1. 鉴权依赖：在 `src/api/deps.py` 提供 `require_platform_admin`（平台管理员 JWT/身份）与 runtime 可见性查询，默认拒绝非属主。
2. 任务写路径：`cancel`/`converge-event` 先执行 `_authorize_task_write`；任务带 `repo_key` 时通过 `check_repo_write_access` 校验仓库写能力，无 `repo_key` 时通过 `task_access.ensure_task_user_access` 校验任务属主/可见性。
3. runtime 凭据与元数据：凭据写操作校验 owner，sessions 列表按可读仓库集合过滤，标签与 refresh-skills 接口校验 runtime 可见性。
4. 仓库诊断接口：`deploy-url`/`host-failure` 校验仓库可读性，拒绝非成员访问。
5. 测试：新增 `tests/mgmt/test_issue_8111_idor_authz.py`，覆盖任务写、runtime 凭据、元数据与仓库诊断的跨租户拒绝及属主放行路径；同步补充管理员 JWT/普通用户拒绝回归。