# Spec: Issue #5362 — atomcode 无终态事件直接 exit=1 的失败证据与受控重试

> Target Branch: weekly-atomCode | 2026-12-03

## Objective
atomcode 引擎非零退出且 JSONL 无终态事件时，平台侧产出可归因的失败证据，并把
「零输出瞬退」与「有输出但无终态」区分为两个机器可读错误面；对前者执行一次受控
重试并留下运行时健康标记。

## Scope
### In Scope
- `src/domains/runtime/agents/executor.py`：退出收敛点无条件采集证据包（stderr 尾部 /
  末 50 行 4KB JSONL / reader_total / parsed_count / stderr_bytes / 耗时 / 脱敏启动参数 /
  atomcode 版本）、错误面判定、零输出瞬退受控重试与 attempt 标记、同 runtime 窗口健康标记。
- `src/domains/runtime/agents/failure_info.py`：`build_failure_info` 增补 `evidence`、
  `runtime_health`、`attempt`，既有字段语义不变；解析/透传链路同步保留。
- 新增 error_code：`ENGINE_EXITED_NO_OUTPUT`（parsed_count=0）与
  `ENGINE_NO_TERMINAL_EVENT`（有帧无终态）；phase=`engine_protocol`，error_type 为
  `EngineProtocolError`。

### Out of Scope
- 不改 atomcode CLI 内核；不重写 ProviderError 既有归因；不做前端改版。

## Acceptance Criteria
- [x] 零输出 stub：`ENGINE_EXITED_NO_OUTPUT`、phase=`engine_protocol`，evidence 含
      exit_code/duration_ms/parsed_count=0/reader_total=0/stderr_bytes=0。
- [x] 输出 1 帧后退出：`ENGINE_NO_TERMINAL_EVENT`，evidence 含最后 N 行原始 JSONL（≤4KB，已脱敏）。
- [x] stderr 非空崩溃：stderr 尾部进入 evidence。
- [x] 零输出瞬退阈值内重试 1 次并留 attempt 标记；两次失败不再重试；重试成功任务正常完成。
- [x] 同 runtime 10 分钟 3 次命中零输出瞬退 → `runtime_health=degraded` 并告警。
- [x] 重试不重复计费、不重复写消息（重试仅在同一事件内进行，首跑零输出无用量/消息）。
- [x] 单测覆盖以上分支；`make lint` 与 `scripts/check-arch.py` 通过。