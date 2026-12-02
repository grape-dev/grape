# agent 治理写动作放开（端到端全 AI 最小闭合集）

> 基线：`weekly-13`。本改动是 #5307 治理裁决的后续放行批次（#5307 保持「默认拒绝、按动作登记」）。
> 决策：安全 owner 裁决「issue 类全放 + merge」，只放三类动作，且每个动作在端点侧绑定
> 「本任务目标」，不可逆动作（删评论/清 artifacts/账户凭据）与 `reopen` 继续拒绝。

## 背景

2026-11-30 的 `fix(tko): move governance guard to capability` 把 `tk_` 一并纳入默认拒绝：
只允许建 PR / 评论，`merge`、`close`、`patch state`、删评论、清 artifacts 全部 403。
后果是流水线在「分流关单」「Spec 写回正文」「交付合入」三处必然撞 403：
vod 的占位/重复/表扬分流只能评论不能关单（`关闭失败待人工`），
issue 的标签/负责人/里程碑写只能建议，qa/sre 的合入要人工点。

## 放开的面（三个动作）

| 动作 | 端点 | 端点侧约束 |
|------|------|-----------|
| 关本任务 Issue | `POST /issues/{n}/close` | `_release_guard_reject(target_issue=n)`：目标必须是本任务 Issue，跨单需显式 `allow_cross_issue` 授权；INFO 审计日志 |
| 改 Issue 元数据 / 追加正文 | `PATCH /issues/{n}` | 只允许 `labels`/`assignee`/`milestone_id`；正文**只追加**（新正文以现值正文为前缀，读回失败 fail-closed）；`state` 一律 403 |
| 合并本链 PR | `PUT /pulls/{n}/merge` | PR 关联 Issue 必须包含本任务（release_guard `related`）；**同一任务不得合并自己创建的 PR**（台账 `origin_task`）；仍走 QA 结论门禁 / merge readiness / 冲突标记扫描 |

## 继续拒绝的面

`reopen`、删评论、清 artifacts、labels/milestones 的独立创建/更新端点、关联仓（linked repo）
上除「建 Issue / 评论 / 读」之外的写操作；`tko_` 接管会话不随 `tk_` 一起放开。

## 实现落点

1. `src/api/auth_caps.py`：新增动作 scope `issue:write`、`issue:close`，`SESSION_TOKEN` 增加
   `REPO_MERGE`（`repo:merge` 原为人类保留，现按动作登记给 agent，端点侧再判自合与门禁）。
2. `src/api/git_repo_api.py`
   - 白名单新增三条（带 scope）：`POST …/issues/{n}/close`、`PATCH …/issues/{n}`、`PUT …/pulls/{n}/merge`；
   - `close_issue` 加 release guard 绑定与审计日志；
   - `update_issue` 加 state 拒绝 + 正文只追加（含读回失败 fail-closed）；
   - `merge_pull` 加 release guard（关联 Issue）+ 自审自合禁止；
   - `create_pull` 台账补写 `origin_task`（自审自合的判定依据）。
3. `src/domains/mgmt/public/__init__.py` + `src/kernel/outbound_ledger.py` + `src/kernel/gsb/route_config.py`：
   新增 `outbound_ledger_origin_task` 读原语（台账归 mgmt，按域原语出口，route_config 登记）。
4. `docs/openapi/10-git-repos.md`：新增「会话 token（`tk_`）写权限边界」表（上述矩阵）。

## 错误码（agent 直接收敛）

`issue_state_denied`、`issue_body_append_only`、`issue_body_readback_required`、
`agent_self_merge_denied`；其余治理写仍是 `takeover_governance_denied`。

## 测试

- `tests/test_auth_caps.py`：tk_ 有 `issue:write` / `issue:close` / `repo:merge`；tko_ 无（不随放）。
- `tests/api/test_tko_governance_deny.py`：三动作对 tk_ 放行、对 tko_ 仍拒；删评论仍拒；
  合入端点自审自合 403。
- `tests/api/test_agent_governance_open.py`：正文只追加（追加放行、改写/截断 403、CRLF 归一）、
  PATCH `state` 403、关闭走 release guard 并在不匹配时 409、PR 关联 Issue 提取、台账无记录返空。

## 兼容与风险

- 无 DB 迁移、无路由新增（三个端点早已存在并在契约里），契约不变；滚动发布即生效。
- 存量 PR 无台账 `origin_task` → 自合判定放行并告警（不追溯历史），新 PR 从下一次 `create_pull` 起受约束。
- 关联仓语义不变（`CAP_ISSUES_UPDATE` 等仍在 `LINKED_ALLOWED_CAPABILITIES` 之外）。
- 技能侧需同步：vod 分流关单改用 `grape git-repo issues close`；issue-cli 正文写回改「只追加」。
  该改动在技能仓，单独发布（流程见 `grape-skill-update`）。