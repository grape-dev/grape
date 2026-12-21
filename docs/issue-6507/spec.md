# Spec: Issue #6507 — 孤儿任务回收：claim 后引擎未启动应回滚释放而非耗尽尝试

> 来源：Issue 评论中的 Issue Agent Spec v2（评级 ready）；本文件为开发侧存档，验收以 Issue 评论 Spec 为准。

## 目标
任务被 claim 后，若超过阈值 `runtime_session_id` 仍为空，判定为「引擎启动失败」：回滚 claim、释放 busy_slot、写入可诊断失败事件并进入 failed 终态，取代重试耗尽后的 `AttemptsExhausted`。

## 现状（根因）
- `runtime_recover_orphans` 的无会话分支仅在 `attempts>=1` 时判死，首次超阈值仍走通用孤儿回炉。
- `sweep_claim_without_session_once` 对无会话任务先原地回队重派，超过 `MAX_NO_SESSION_RETRIES` 才落 improved 终态；重派后同一引擎再次认领仍无会话，最终以 `AttemptsExhausted` 收口，任务卡死且失败原因被误标。
- 两条回收路径的失败归因不统一，事件写入把「引擎没起来」与「任务重试耗尽」混为 `AttemptsExhausted`。

## 成功标准
- 无会话任务超过阈值即收敛为引擎启动失败终态，不再出现 `AttemptsExhausted`。
- busy_slot 归还，claim 行不再残留在 running/dispatched。
- 事件 `failure_info.error_type` 为专用值，message 含 `runtime_session_id empty` 与已等待时长。
- 未超阈值不判死；重复回收/已终态任务幂等跳过。
- `recover-orphans` 与 sweeper 两条路径同阈值、同失败文案、同归因。

## 范围
- In：`src/domains/runtime/routes/runtime.py`（`runtime_recover_orphans` 无会话分支）、`src/domains/runtime/engine/sweep_no_session.py`（去除重试耗尽）、`src/domains/runtime/agents/failure_info.py`（专用 error_type/文案）、`src/domains/runtime/engine/service.py`（级联终态归因透传）、对应测试。
- Out：不改引擎侧启动实现（设备/引擎可用性治理）；不改排队策略与派发对象选择；不新增库表字段。