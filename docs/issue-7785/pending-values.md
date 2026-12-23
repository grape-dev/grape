# Issue #7785 Pending Values

- `src/domains/runtime/engine/repogit.py` 中 `_GIT_CONFIG_TIMEOUT`（15s）、`_REV_PARSE_TIMEOUT`（15s）、`_LS_REMOTE_TIMEOUT`（30s）的实测延迟分布仍为 `<undecided>`：5 源测量待执行；当前值沿用本地 warm cache 与跨洲网络经验值。

- `src/domains/runtime/event_store.py` 中 started_at 校正的 1.0s 时间容差需「events/agent_tasks 时间写入的秒级截断与时钟偏差实测」定值：过大可能把独立记录误判为派发时刻，过小漏校正；当前沿用 1.0s。
