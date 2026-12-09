# Spec: Issue #5472 — 解除托管清理机器人凭据，再托管不再 403

## Objective
修复「托管 → 解除 → 再托管」稳定 403：解除托管时清理仓库级 bot/webhook 凭据；
托管/修复托管前真实校验仓库级机器人协作者权限，失效即清理并回落邀请流程；
失败阶段与原因可查询；存量残留凭据可 dry-run 审计并分批修复。

## Scope
### In Scope
1. `repo_cleanup` 级联清理补齐 `grape_t_repo_credentials`（bot/webhook）。
2. `repos.py` 托管入口不再把 `source=rc` 直接视为可用，改为权限校验后回落邀请。
3. repair-host 复用同一校验。
4. 未注册仓库的托管失败落库（仓库、阶段、原因码、时间）。
5. 存量残留凭据 dry-run 报告 + 分批幂等修复脚本。

### Out of Scope
- 不改上游平台权限模型；不做凭据体系重构；不做大范围前端改版。

## Technical Approach
- 新增 `validate_repo_bot_credential`：按平台查询机器人协作者权限，返回
  valid / invalid / unknown；401/403/404 或权限不足 = invalid。
- 新增 `invalidate_repo_bot_credentials`：删除 rc bot/webhook 行，清 legacy 列与
  过期状态，best-effort 审计；供托管、repair-host、存量脚本共用。
- repo_cleanup 在 mgmt 段后调用凭据清理原语并计入统计。
- 新增 `repo_host_failures` 表承载未注册仓库失败诊断，`upsert_host_status` 分流写入。
- 新增 `scripts/repair_stale_repo_credentials.py`：默认 dry-run、分批、幂等。

## Acceptance Criteria
- [ ] 托管 → 解除 → 再托管成功，无需人工干预。
- [ ] 残留凭据 + 机器人已离仓：托管识别失效、清旧凭据、走邀请流程。
- [ ] repair-host 复用校验并真正修复。
- [ ] 未注册仓库失败落库，页面/接口可见阶段与原因。
- [ ] 解除托管后 bot/webhook 凭据行为空，重复解除幂等。
- [ ] GitHub 同路径走同一校验并回落邀请。
- [ ] 存量 dry-run 报告 + 分批修复可审计、可回滚。
- [ ] 权限矩阵（200/401/403/404/权限不足）与清理级联测试覆盖。