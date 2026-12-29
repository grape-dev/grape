# Issue #8152 — 需求规格：引擎管理面 desired-plugins 写权限校验

## 目标
为 `PUT /api/settings/agent-runtimes/{rid}/desired-plugins` 补齐按引擎 scope 区分的写权限校验，越权调用一律返回 403 且不修改 `desired_plugins`。

## 范围
- 仅本接口（`src/domains/mgmt/routes/settings.py` 的 `put_agent_runtime_desired_plugins`）。
- `scope=global`：仅平台管理员（复用 `_is_platform_admin`）。
- `scope=user`：仅引擎归属本人。
- `scope=repo`：调用 `check_repo_write_access(user, repo_key, "repo.settings.write")`。
- 校验发生在 `_rt.set_desired_plugins` 之前；不可见或不存在 rid 维持 404。

## 范围外
- `POST /api/settings/agent-runtimes/refresh`（Issue #8163）。
- `POST /api/im/dingtalk/card-setup` 仓库写权限校验（Issue #8164）。
- 读接口可见性及全局鉴权模型调整。

## 验收
- 普通用户修改 `scope=global` 引擎返回 403，`desired_plugins` 不变。
- 非所有者修改 `scope=user` 引擎返回 403，所有者本人可正常修改。
- 仅仓库读权限成员修改 `scope=repo` 引擎返回 403，仓库写权限成员/管理员可正常修改。
- 不可见/不存在 rid 维持 404；正反例回归测试与现有测试全部通过。
