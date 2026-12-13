# Plan: Issue #6583 派发链四段闭环

## 方案

新增纯函数模块 `src/domains/runtime/pipeline/dispatch_closure.py`，集中定义四段闭环
的判定与数据形状，再由现有链路复用，避免派发入口、事件存储与收尾链路各写一套。
每个纯函数都必须有生产调用点，不保留仅测试引用的孤岛。

## 落点（与实际接线一致）

| 闭环 | 模块 |
|---|---|
| 决策三态 | `pipeline/dispatch_closure.py`；`task_type_routing.py` 产出 decision；`issues_center.py` 消费 decision 落显式审计（自动 no_match / 显式 mismatch）；`event_pipeline.py` L1 skip 落 decision_skip 审计 |
| 派发回执 | `event_store.py`：append/排队写 accepted（真实 seq）、派发写 dispatched、认领写 picked+started、终态写 failed；payload 保留 history 供回看 |
| 有界重试 | `pipeline/dispatch_closure.py` 的策略；`service.py` 派发期停放直接复用 `plan_dispatch_retry`（≤2 次 / 30s·120s / 目标活跃事件拒绝） |
| 收尾断言 | `engine/result_validity.py` 拒绝空结果与仅开场白/计划句；无交付证据由既有 `delivery_verify` 覆盖 |
| 失败分层 | `pipeline/dispatch_closure.py` 分类；`engine/transient_retry.py` 以 `INFRA` 统一编码进入可重试层；告警复用 `pipeline_failure_notify` |

## 关键决策

- 回执写入事件 `payload.dispatch_receipt`，不新增数据库列；history 记录每次流转
  （state + 真实 event seq），过程可回看。
- 回执幂等键 = issue + 目标节点 + 真实 event seq；accepted 必须等落盘拿到 seq 后写。
- `skip` 与 `fail` 同样要求显式留痕：语义上都不派发，不能静默。
- 收尾断言只对「应交付」角色（coding/issue/qa/sre）收紧，路由类短结论保持放行，
  避免误杀正常回复。
- infra 判据按词边界匹配（避免 `oom` 误中 room/zoom/bloom）；infra 编码统一为
  `transient_retry.INFRA`，事件回执与重试队列不再各存一套。
- 派发期重试进入既有停放/认领通道，复用现有退避、幂等与耗尽告警，不另造重派器。

## 风险

- 结果文本判据可能误杀正常短结论：仅识别强开场白前缀，且已有结论/交付词即放行。
- 回执推进依赖事件 payload 读改写：全部包在 try/except，失败不影响主状态。
