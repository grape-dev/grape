# Spec: Issue #6672 — 业务 API 探测归因 / 回退去重 / 日志采样 + 网关放行

> 平台级 Spec 见 Issue #6672 评论 209351242；本文为代码侧承接细化。
> 基线：`dev-liufei` @ `9a8bd569`。

## 目标

- 探测失败可归因：403 规则拒绝（`denied`）与 404/3xx/HTML 前端接管（`frontend_takeover`）在探测明细、日志与返回诊断中分别标注。
- 回退不再 no-op：`_resolve_business_base()` 的回退目标不选被 403 拒绝的候选；全部候选被拒时返回 degraded 标记（不注入被拒基址）。
- guard 失败日志按基址 60s 固定窗口采样（`src/kernel/log_dedupe.WindowDeduper`），跨 runtime 共享窗口，消除 ERROR 刷屏。
- 运维侧：为 worker 出口 1.92.126.251 放行 `/api/health`、`/api/issues/mine`（或改内网直连），由本链路 sre 节点执行；本仓交付可执行变更清单。

## 范围

- 改：`src/kernel/prompt_builder.py`（`_probe_health` / `_probe_business_issues` / `_probe_business_api` / `_resolve_business_base`）。
- 复用：`src/kernel/log_dedupe.WindowDeduper`（不新增采样实现）。
- 新增：`tests/kernel/test_issue_6672_business_probe_attribution.py`；`deploy/issue-6672-worker-egress-allow.md`（sre 变更清单）。

## 验收

- 403 HTML → `denied`；404/3xx/HTML → `frontend_takeover`（单测断言探测明细与日志标注）。
- 回退目标 ∉ 被拒候选集合；全部被拒 → 返回 `("", "degraded")` 且不再注入被拒基址。
- 同一基址 guard 失败日志 60s 窗口内仅 1 条（跨 runtime_id 折叠）。
- 两条 Prometheus 10m 归零（运维放行后）：`nginx-error` 的 `access forbidden by rule` 与 `grape-prod` 的 `injection guard failed`。
- 现有相关测试（3766/6023/1731 等）保持全绿。
