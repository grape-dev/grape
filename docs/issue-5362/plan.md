# Plan: Issue #5362 — atomcode 无终态退出的证据与受控重试

## 实现要点
1. **证据包**（executor `_run_once_impl` 收尾）
   - 新增 `_build_failure_evidence()`：exit_code、duration_ms、reader_total、parsed_count、
     stderr_bytes、terminal_seen、stderr_tail、jsonl_tail（末 50 行/4KB）、launch_args、
     atomcode_version、attempt、error_code、runtime_health。
   - 文本统一走既有 `_redact` 脱敏；无条件采集，不再依赖 stderr 为空分支。
2. **错误面**（executor `_classify_atomcode_failure`）
   - `exit_code != 0 && !terminal_seen && parsed_count == 0` → `ENGINE_EXITED_NO_OUTPUT`。
   - `exit_code != 0 && !terminal_seen && parsed_count > 0` → `ENGINE_NO_TERMINAL_EVENT`。
   - 两者 `error_type=EngineProtocolError`、`phase=engine_protocol`，done 事件透出。
3. **受控重试**
   - 仅当 `error_code==ENGINE_EXITED_NO_OUTPUT && exit_code!=0 && parsed_count==0 &&
     stderr 为空 && duration_ms < 60000` 时在同一事件内重跑一次（不带 session）。
   - 重试 done 标 `attempt=2` 并写入首跑 `first_*` 证据；两次失败不再触发。
4. **运行时健康**
   - 进程内 `_RUNTIME_ZERO_OUTPUT_HITS` 按 runtime key 维护 600s 滑动窗口，命中 3 次
     置 `runtime_health=degraded` 并 warning 告警；done/evidence/failure_info 透出。
5. **failure_info 透传**
   - `build_failure_info` 增 `evidence`/`runtime_health`/`attempt`（仅非空写入）；
     `sanitize_evidence` 白名单字段 + 脱敏 + 4KB 截断；parse/finalize/stream 往返保留。
   - direct_executor 从 done 读取这些字段并传入 `failure_info_for_stream`。

## 幂等性
重试复用同一事件执行（event_active_guard 已原子抢占），不新建事件/不重复调度；
首跑零输出不产生 usage/消息，重试成功只计一次用量。测试断言 usage 唯一。

## 测试
`tests/runtime/test_issue_5362_atomcode_failure_evidence.py`：零输出归类/重试、
有帧无终态、stderr 尾部、重试成功幂等、两次失败不重试、窗口健康标记与过期、
failure_info 证据往返与脱敏。