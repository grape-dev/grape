# Autopilot 授权面收口：repo_key 必填与已知接受风险

> Issue #7395（2026-12-17）| 目标分支 `dev`

## 用户拍板口径（原文）

> 绑仓即可建 + 一次永久（2026-12-17）

- **绑仓即可建**：建单要求 `repo_key`，鉴权沿用仓库可见校验（`check_repo_access`）——登录且对该仓库有读权限即可建单，不设管理员/托管人门槛。
- **一次永久**：不引入 `expires_at`、续期确认、审批流；任务长期有效是明确决策。

## 收口内容

- `POST /api/autopilot/tasks`：`repo_key` 必填；空串/纯空白返回 `400 + REPO_KEY_REQUIRED`，缺省/`null` 返回 `422 + REPO_KEY_REQUIRED`。
- `PUT /api/autopilot/tasks/{id}`：禁止把任务 `repo_key` 清空，空值返回 `400 + REPO_KEY_REQUIRED`。
- 任务/执行访问（`get`/`update`/`delete`/`trigger`/订阅/执行查询）：存量任务 `repo_key` 为空时返回 `409 + TASK_REPO_KEY_MISSING` 并记 warning，不再静默放行。
- 存量空 `repo_key` 任务：不迁移、不停用，继续按现状派发；清单由 `scripts/audit_autopilot_repo_key.py` 只读盘点。

## 已知接受风险

| 编号 | 风险 | 处置 |
|------|------|------|
| C3 | 派发前无人工确认，任务按 cron 自动发起执行 | 已知接受（用户拍板），不新增审批流 |
| C4 | 任务无时效约束，创建后长期有效 | 已知接受（用户拍板），不新增 `expires_at` |

后续 QA/架构复审不得以「缺少时效字段」「缺少派发确认」「缺少审批状态机」判为缺陷；如需调整须由用户重新拍板。