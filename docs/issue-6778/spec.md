# Spec: Issue #6778 — coding runtime git 凭据通道与交付阶段

> Target Branch: dev-zj | 2026-12-14 | base a6a2c170dd

## Objective
coding 任务的工作区在缺少 git 凭据通道时于 workspace 阶段失败，并给出与 `permission`
不同的归因；已实现但未推送的交付在工作区归档后仍可一键重推。

## Scope
### In Scope
- workspace 阶段校验 push 实际消费的 `core.askpass`（消费 `_configure_worktree_askpass` 的 readback 结果）与 gitdir（含 `.git-session`）可用性，缺失即 fail-fast。
- `failure_info.error_type=CredentialUnavailable`，与 `permission` 区分。
- 推送点输出结构化 `error_code=DELIVERY_FAILED`，四个收口入口统一归入 `phase=delivery` 与独立 `error_type=DeliveryFailed`；凭据/权限标记不并入 delivery。
- `worktree.bundle` 未推送提交幂等重推（建/推分支，可选开 MR）。
- 归档 dirty/untracked 计数升 WARN，并写入可查询的事件记录。

### Out of Scope
- 凭据签发与权限模型。
- GitHub/GitLab 差异实现。
- 人工 MR 合并。

## Acceptance Criteria
- [ ] `core.askpass`/gitdir 缺失的 coding 任务在 workspace 阶段失败，`error_type=CredentialUnavailable`。
- [ ] 推送失败事件显示 `phase=delivery` 与 `error_type=DeliveryFailed`。
- [ ] 对含未推送提交的 `worktree.bundle` 调用 repush 可建/推分支（可选开 MR），重复调用幂等。
- [ ] 事件详情可查看 dirty/untracked 归档告警。
- [ ] 新增对外端点完成契约重定基并登记 public 操作清单；回归套件登记进 CI 门禁。