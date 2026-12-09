# Plan: Issue #5454

## 方案概述

在失败收口处新增单点话术层：结构化失败入参 `{tool, code, path, line, summary, ...}`
由话术层归一原因后渲染两条通道——`render_user`（三段式）与 `render_log`（技术明细）。
需要用户选择的失败由 `awaiting_input_payload` 产出既有 `awaiting_input` 载荷，
服务端 `declare_issue_awaiting_input` 幂等落状态，等待期不推进不自行收尾。

## 改动

1. 新增 `src/domains/runtime/agents/failure_phrasing.py`
   - 原因枚举与分类：只读/受保护、权限不足、安全策略、未归类兜底。
   - 固定「原因 → 动作」映射（每类 ≥2 项）。
   - `render_user` / `render_log` / `render_pair` 双通道。
   - 范围开关 `GRAPE_FAILURE_PHRASING_SCOPE`（默认 `pipeline`，chat/autopilot 关闭）。
   - 路径脱敏：内部前缀（workspaces/issues 工作区）剥离为仓库相对路径。
   - `awaiting_input_questions` / `awaiting_input_payload` 生成等待确认问题。
2. `failure_attribution.failure_summary` 接入：仅三类拒绝改三段式，未归类保持旧摘要；
   新增可选 `payload` / `scope` 参数，向后兼容。
3. `issues_center.declare_issue_awaiting_input`：active/processing → awaiting_input
   幂等条件更新，复用 `maybe_notify_review_point_status` 卡片触达，不新增状态。
4. 测试 `tests/runtime/test_issue_5454_failure_phrasing.py`。

## 兼容与风险

- 旧调用方不传 `payload`、保持默认 scope → 通用失败行为不变。
- chat/autopilot 走 `legacy_text` 或原摘要，风格不变。
- 未归类不自动挂起等待，避免把普通错误当用户判断项。
- 只改用户话术与等待语义，不删日志字段、不改权限模型。