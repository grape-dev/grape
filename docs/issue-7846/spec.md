# Issue #7846 — a2a 无关联 PR 基线解析失败的 worker 侧补偿通路

## 目标
新 Issue 无关联 PR 时，`grape a2a handoff` 因基线解析失败后，worker 侧可通过两条补偿通路恢复：
1. `a2a base sha resolve` 回填到事件的 `target_base_sha` 按 Issue 作用域被后续 handoff / 派生事件复用；
2. 失败事件的重派入口对 WORKER 会话令牌（`tk_`）可用，且仅限自身会话相关事件。

## 范围
- 派发目标基线解析（`apply_a2a_sha_authority`）在事件自身无快照时，读取同 Issue 最近已解析的
  `target_base_sha`（排除 unresolved 标记），作为既有快照进入解析链；
- 只读解析出口 `POST /api/a2a/base-sha/resolve` 同步复用同 Issue 最近已解析快照；
- `POST /api/events/{seq}/redispatch` 鉴权由 `user_only` 调整为 `user_scope 或 WORKER 会话`；
  WORKER 会话仅可重派同仓且属于本会话任务 / 由本会话事件派生的失败事件，且不能清除自循环标记；
- 文档与契约副本同步更新重派端点令牌作用域。

## 非范围
- #7779 的根因修复（无关联 PR 时基线解析必然可回退到默认分支）；
- #7089 的 `redispatch --dry-run` user_only 问题；
- 人工运维侧 POST API 行为变更。

## 验收
- 回填基线 sha 后再次 handoff / 派生新事件复用该 sha，不再落 `no_associated_pr`；
- WORKER 会话令牌可重派自身会话相关失败事件，越权事件 / 跨仓 / tko_ 仍被拒绝；
- 现有测试与新增回填复用、worker 重派用例通过。
