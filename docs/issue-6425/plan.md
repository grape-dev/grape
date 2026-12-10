# Plan: Issue #6425

## 方案设计

1. **完整性口径单一实现**（`db.py`）
   - `managed_repo_credential_states(repo_keys=None)`：批量读取 `managed_repos`（webhook_id、host_user_id、webhook_secret）与 rc 非空 `bot`/`webhook` key，按同一口径输出 `{has_webhook, has_secret, has_push, complete, missing}`。
   - `managed_repo_credential_state(repo_key)`：单仓封装。
   - `set_managed_repo_host_user(repo_key, host_user_id)`：写托管人。
   - `reconcile_credential_host_status(repo_key)`：写入后重算 `host_status`（完整清空；缺推送凭据 → `credential_missing`）。

2. **列表判定**（`repos.py::_filter_repos`）
   - 用批量状态覆盖 `is_hosted`，输出 `credential_missing` / `credential_missing_fields`。
   - `host_status` 对半截记录覆盖为 `credential_missing`。

3. **托管写入门禁**（`repos.py::host_repo` 成功出口）
   - webhook 落库后重算；缺项写 `credential_missing` 并返回 `hosted=false`。

4. **补绑接口**
   - `PUT /api/repos/{owner}/{repo}/host-user`：当前账号可用即写 `host_user_id`，重算状态。
   - 仓库级 Token 复用既有 `PUT /api/repos/{owner}/{repo}/bot-token`，写后重算。

5. **设置页**（`settings.py`）
   - GET 返回完整性状态；PUT 写 token 后重算。

6. **前端**（`ReposView.vue`）
   - `repoStatusText` 增加「缺推送凭据」；卡片对 `credential_missing` 显示补绑按钮。

7. **存量脚本**（`scripts/repair_credential_missing_repos.py`）
   - 复用 `db.py` 口径，默认列出，`--execute` 写 `host_status=credential_missing`。

## 任务拆解

| 编号 | 任务 | 验证 |
|------|------|------|
| T1 | db 完整性判定 + 写托管人 + 重算 | 单测 |
| T2 | 列表/托管列表状态输出 | 接口单测 |
| T3 | 托管写入门禁 | 单测 |
| T4 | host-user 补绑接口 | 单测 |
| T5 | settings 返回/重算 | 单测 |
| T6 | 前端标记与入口 | 手工/快照 |
| T7 | 存量脚本 | dry-run 单测 |
| T8 | 回归 | pytest 相关套件 |