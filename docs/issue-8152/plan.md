# Issue #8152 — 方案设计

## 改动点
- `src/domains/mgmt/routes/settings.py`：
  - `put_agent_runtime_desired_plugins` 复用 `get_agent_runtimes` 可见性结果定位引擎，保留 404 语义。
  - 定位后、`_rt.set_desired_plugins` 前按 `scope` 执行写权限校验：
    - `global`：`_is_platform_admin(user)`。
    - `user`：比对引擎归属（凭据 owner 用户名，或本机引擎 `owner_id`）与当前用户。
    - `repo`：解析凭据仓库键后调用 `check_repo_write_access(user, repo_key, "repo.settings.write")`。
  - 未通过校验直接抛出 403，不进入写入与审计路径。
- `tests/mgmt/test_issue_5490_agent_plugin_editing.py`：
  - 既有写入用例改用归属当前用户的个人引擎。
  - 新增参数化正反例：三类 scope 的越权拒绝（403 且 `desired_plugins` 未变）、合法角色放行，以及不可见 rid 404。

## 设计决策
- 沿用相邻引擎管理写接口状态码口径，不新增权限模型。
- 仓库 scope 通过凭据原始仓库键调用既有写能力校验，保留平台前缀。
