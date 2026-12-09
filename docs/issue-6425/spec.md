# Spec: Issue #6425 — 已托管仓库缺托管人/推送凭据，界面仍显示已托管且无补绑入口

> Target Branch: arch-weekly-11-yaw

## Objective

- 消除「半截托管」：`managed_repos` 中 webhook 已建立、但缺推送凭据（仓库级 bot token 或托管人 `host_user_id`）的记录，不再显示为「已托管」。
- 提供补绑入口：已托管但缺凭据的仓库可直接补绑仓库级 Token 或用当前账号作为托管人，无需解除托管重来。
- 成功标准：半截记录可被识别并标记 `host_status=credential_missing`；新建/重托管走完整性校验；补绑后状态恢复。

## Scope

### In Scope
- 托管落库后的凭据完整性校验：webhook、验签密钥、推送凭据三者齐备才算完整托管。
- 仓库列表/托管列表的 `is_hosted` 纳入凭据完整性，输出 `credential_missing`。
- 补绑入口：仓库级 Token（复用既有 bind 接口）+ 指定当前账号为托管人（新增接口）。
- 仓库设置凭据页展示缺失项，保存后重新判定状态。
- 存量巡检脚本（默认只读，`--execute` 标记）。

### Out of Scope
- 个人级 `user_credentials` 与仓库级凭据存储模型重构。
- 托管流程之外的其他凭据策略改造。

## Technical Approach

- 凭据完整性口径（单一实现，`src/domains/mgmt/user/db.py::managed_repo_credential_states`）：
  - `has_webhook` = `webhook_id > 0`
  - `has_secret` = `managed_repos.webhook_secret` 非空 ∨ rc `webhook` 行非空 ∨ 存在仓库级 bot 凭据（路径 A 用 bot token 验签）
  - `has_push` = rc `bot` 行非空 ∨ `host_user_id` 非空（非 `''`/`'0'`）
  - `complete` = 三者齐备；`missing` 记录缺项
- 列表判定：`is_hosted = in_managed && complete`；webhook 存在但凭据不全 → `host_status=credential_missing`。
- 托管写入：webhook 写入成功后重新判定，缺项写 `host_status=credential_missing`，不写成功态。
- 补绑：新增 `PUT /api/repos/{owner}/{repo}/host-user`，校验当前账号在该平台有可用用户凭据后写 `host_user_id`；仓库级 Token 复用 `PUT /api/repos/{owner}/{repo}/bot-token`。
- 存量治理：`scripts/repair_credential_missing_repos.py` 用同一完整性口径巡检。

## Affected Modules

| 模块 | 改动 |
|------|------|
| `src/domains/mgmt/user/db.py` | 完整性判定（单条/批量）、写托管人、状态重算 |
| `src/domains/mgmt/routes/repos.py` | 列表 `is_hosted`/`credential_missing`、托管写入门禁、补绑接口 |
| `src/domains/mgmt/routes/settings.py` | 凭据页返回/保存后状态重算 |
| `src/api/frontend/app/src/views/ReposView.vue` | 缺凭据标记与补绑入口 |
| `scripts/repair_credential_missing_repos.py` | 存量巡检/标记 |

## Acceptance Criteria

- [ ] 新建/重新托管且凭据齐备后，任务可 clone/push（现有链路不回归）。
- [ ] `webhook_id>0`、`host_user_id=0`、bot 凭据为空的记录：列表不再 `is_hosted`，显示「缺推送凭据」。
- [ ] 通过补绑入口绑定 Token / 指定托管人后，状态恢复为完整，任务重跑成功。
- [ ] 存量同类记录可被脚本批量识别并标记 `credential_missing`。
- [ ] 现有测试通过，新增测试覆盖完整性校验与补绑路径。

## Risks & Mitigations

| Risk | Mitigation |
|------|------------|
| 批量判定性能 | 列表按需一次性批量读 rc 非空 key，避免逐仓多查询 |
| 误判正常托管 | 路径 A bot token 视为验签密钥，避免误报缺 secret |
| 存量误改 | 巡检默认只读，改库需显式 `--execute` |