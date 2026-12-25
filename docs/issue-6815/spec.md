# Spec: Issue #6815 — patrol 单轮 336–380s 性能收敛（≤30s）

> 权威 Spec 已由 Issue Agent 发布于 Issue #6815 评论（Developability: ready）。本文件为仓库侧落点摘要，冲突时以 Issue 评论为准。

## 目标

patrol 巡检单轮从 336–380s 降到 ≤30s，每轮候选（0–10）检出集合不减少。

## 热点（现状证据）

1. `no_handoff` 空候选相位 240–263s：`detect_no_handoff_tasks` 逐任务行级反查（issue_terminal / issue_status / structured_handoff_exists / has_newer_issue_event / result_text），不享受 `_ScanEvidence` 批量证据缓存（`_EVIDENCE` 生命周期只覆盖 `detect_broken_chains`）。
2. `broken_chain` 98–101s 固定成本：两检测各自分页 `_iter_completed_tasks` + 各自预取，窗口快照未复用。

## 方案（见 Technical Approach）

- 抽取纯谓词预过滤 `_prefilter_completed_tasks`（known episode → PR 订阅 → 缺键 → 未超窗，与两检测原内联谓词逐字等价），断链/交接缺失双检测共享同一窗口快照。
- `detect_no_handoff_tasks`：零候选 → 相位级短路返回（无行级反查）；有候选 → 在共享 `_ScanEvidence` 下判定（批量证据命中即零查询）。
- `detect_broken_chains` 保留判定语义：预过滤/证据可由调用方注入（None=自行构建，独立调用兼容），无候选分支提前退出。
- 探针 `_scan_probe_has_candidates` fail-open 语义不动。

## 验收（Acceptance Criteria）

- 0 候选轮 `no_handoff` 相位 ≤500ms 且行级查询计数为 0（`timings["no_handoff.candidates"]==0` 短路）。
- broken_chain 判定语义不变，检出集合逐条一致（共享快照前后等价回归）。
- 候选产出不下降、insert 行为不变；探针异常仍 fail-open。
- 现有测试通过 + 新增零候选/N 候选回归用例。
