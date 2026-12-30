# Issue #8111 — 需求规格：跨租户越权（IDOR）收口

## 目标
收口 runtime 凭据、任务写操作与元数据读接口的跨租户访问，保证非属主请求被拒绝且不泄露任务或引擎存在性。

## 范围
- `src/api/deps.py`：新增平台管理员校验与 runtime 可见性判定（`require_platform_admin`、`require_runtime_visible`、`assert_runtime_visible` 及可见性行解析辅助）。
- `src/domains/runtime/routes/runtime.py`：`cancel`/`converge-event` 走 `_authorize_task_write`（含 repo_key 时校验仓库写权限，否则校验任务属主可见性）；sessions/tags/refresh-skills 等读接口收紧为属主或可见成员。
- `src/domains/mgmt/routes/settings.py`：runtime 凭据改名/并发上限等写操作校验凭据属主。
- `src/domains/mgmt/repo_visibility.py` 与 `routes/repos.py`：仓库元数据按可读仓库集合过滤。

## 验收
- 非属主取消/收敛任务返回 403/404 且不触碰任务行；属主或仓库成员可成功执行并保持已发布 200 响应形状。
- 平台管理员 JWT 可访问 runtime 管理端点，普通用户返回 403 `Admin only`。
- 非属主读写 runtime 凭据、会话、标签、refresh-skills 与仓库诊断接口被拒绝。
- 新增回归套件覆盖上述拒绝与放行路径。