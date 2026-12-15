# Issue #6274 — 方案设计（plan）

## 模块边界

### 问题 4
- `src/domains/runtime/public/__init__.py`
  - 新增 `autopilot_skill_candidates(user_id, repo_key, q="", scope="")`：skill 归运行域，
    在此拼可见范围（repo 级不限 agent_type + 通用 auto/empty）。
- `src/domains/mgmt/routes/autopilot.py`
  - 新增 `GET /skill-candidates`（路由前缀 `/api/autopilot`），校验仓库归属后委托运行域。
- `src/api/frontend/app/src/views/AutopilotView.vue`
  - `openSkillPicker()` 改调新接口，响应映射沿用 `autoSkills` 结构。
- `src/api/frontend/shell/index.html`
  - `autopilot-view.js?v=` 82 → 83（源指纹棘轮同步）。
- `tests/api/test_frontend_bundle_source_ratchet.py`
  - 同步 `FROZEN`/`SHIPPED` 的 autopilot 指纹与版本。

### 问题 3
- `src/domains/runtime/engine/serial_pr_guard.py`（新，纯逻辑）
  - 读取 `GRAPE_SERIAL_PR_BLOCK_HOURS` / `GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT`；
  - `evaluate_serial_pr_blocks(lifecycle, now_ts, threshold_sec, release_enabled,
    waiting_issues=None)`：输入 `(repo_key, pr_number, latest_event_type, opened_ts[, issue_id])`
    与 `(repo_key, issue_id, waiting_since_ts)`，输出每仓库阻塞统计（含 issue 号 / 原因）。
- `src/domains/runtime/public/__init__.py`
  - `serial_pr_block_metrics(scan_limit=None)`：从 `events` 表读取 PR 生命周期与 coding
    派发事件，构造 lifecycle + waiting_issues 后委托纯逻辑，返回
    `{repo_key: {"serial_pr_blocked": n, "blocked_items": [...]}}`（blocked_items 含
    issue 号 / PR 号 / 阻塞原因 / 时长）；
  - `serial_pr_release_allowed()`：暴露超时解除串行开关；
  - `serial_pr_creation_allowed(repo_key, issue_number)`：coding 侧建 PR 放行闸门
    （`src/api/git_repo_api.create_pull` 在 worker 会话 + `feat/issue-N` 分支时消费）。
- `src/domains/insight/observability/alerts.py`
  - `SEED_RULES` 增加 `serial_pr_blocked`（repository 维度，warning，`for_sec` 去抖）；
  - `_repo_metrics()` 合并 `serial_pr_block_metrics` 结果（自带存在期 → 恢复时归 0 resolved）。

## 关键取舍

- **不新增表/迁移**：复用 `events` 台账 + `obs_alert_*` 既有规则/事件生命周期。
- **不做全量历史扫描**：只查 `pull_request_opened|merged|closed` 且 `created_at ≥ presence_cutoff`
  （默认 30 天存在期，覆盖长期待 review 的顽固 PR）并带 `LIMIT`，既有去重/静默由告警引擎承担。
- **超时解除串行默认关闭**：关闭时行为与现状一致（阻塞告警）；开启时指标归 0，后序可先建 PR。
- **repo 级技能候选不按 agent_type 收窄**：定时任务可复用仓库自建技能；纯指令模式仅留空 Skill。

## 测试

- `tests/runtime/test_issue_6274_serial_pr_guard.py`：纯逻辑 + events 指标（SQLite）。
- `tests/runtime/test_issue_6274_autopilot_skill_candidates.py`：候选集合（repo 级可见）、
  `resolve_skill_id` repo scope 命中、纯指令留空仍可选。
- `tests/insight/test_issue_6274_serial_pr_alert.py`：种子规则存在 + 指标可触发。
- 前端棘轮测试同步。

## 影响面

- 新增模块不形成模块级环（serial_pr_guard 只依赖标准库）。
- `_repo_metrics` 追加一次有界 events 查询，失败独立 try/except，不连带既有指标。