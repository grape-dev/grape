# Spec: Issue #5380 — 工作区阶段异常归因口径收敛

## 目标
同一「工作区基线失配」失败恒归 `WorkspaceSetupError` + `phase=workspace`；仅确有外部终止且无阶段异常时使用 `ProcessKilled` + `phase=terminated`，并保留原始终止线索。obs `task_failed` 输出根因类别（workspace / engine / dispatch），失败分桶不再被拆散。

## 现状与根因
- 事件 158954 为 `WorkspaceSetupError/workspace`，158740、158693 同 message、`exit_code=-1` 却为 `ProcessKilled/terminated`。
- `failure_info.classify_phase()` 对 `exit_code<0` 判 `terminated`，`infer_error_type()` 映射 `ProcessKilled`；`finalize_failure_info` / `fallback_failure_info` / `failure_info_for_exit` / `failure_info_for_cascade` 先按退出码猜阶段，未识别 message 已是工作区阶段异常。
- 158954 正确仅因该路径显式传入 error_type/phase。

## 范围
### In
- `failure_info.py`：复用 `repogit.parse_baseline_error_text`（issue+reason 齐备）+ `WORKSPACE_BASELINE_UNAVAILABLE` 识别工作区阶段异常；四个收口入口统一判据。
- 优先级：显式 cause 标签 > 阶段异常 > 退出码推断。
- 阶段异常命中 → `WorkspaceSetupError/workspace`，原始终止线索写入 `cause` / `upstream_error_type`；真实终止补 `cause`（不回归 #4448 / #3433）。
- `events_view.task_failed` 增量字段 `root_cause`（取自关联事件 failure_info），`detail` 文本不变。

### Out
- #5325 / #5001 基线分叉根因；#4448 SIGTERM 无原因场景；worker 引擎内部改造。

## 验收
- 158954 / 158740 / 158693 等价回放均 `WorkspaceSetupError/workspace`。
- SIGTERM 无阶段异常仍 `ProcessKilled/terminated` 且带 cause。
- 阶段异常 + 终止以阶段异常为主归因，终止线索可查。
- obs `task_failed.root_cause` 可判别，按 error_type 聚合不再分桶。
- 既有 #3433 / #4448 断言全通过。

## 风险
- 文本误判：复用已校验 issue+reason 的解析器，半截文本不命中。
- 字段增量：`detail` 不变，新增字段向后兼容。