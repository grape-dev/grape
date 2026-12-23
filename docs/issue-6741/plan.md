# Plan: Issue #6741

## 设计决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 断连判据 | 结构化 `error.data` 优先，文案签名兜底 | 现场载荷把原因放在 `data.details`；`details` / `message` / `reason` / 裸 `gateway` 都是通用键或容器名，按内容匹配签名而非按键名（按键名认会把无关错误算成断连），只有 `gateway*` 专用键按键名认定 |
| 断连原因取数 | 只取散文键（`details` / `message` / `reason` / `gateway`），不整段 dump `data` | `data` 其余键是网关私有补充（`gateway_session_id` 等原始 id）；整段序列化会把 id 写进对外可见的原因，绕开 `session_id` 字段掩码 |
| 拍平文案脱敏 | 拍平前递归剔除网关私有键（`GATEWAY_PRIVATE_DATA_KEYS`），断连日志用已掩码 id | 拍平文案会落任务 `errors` 并被 `failure_info.message` 取作失败主字段——与 `session_id` 并列的对外通道；只掩码字段时原始 id 仍可据此对该网关发起 `session/resume` |
| 断连后动作 | 一次 `session/resume` 查询 | 网关原文要求按 session id 确认，且明确 `do not resend the work` |
| 完成态判定 | **不判定**（`resume_outcome=undetermined`） | hermes resume 不带历史回放、响应只回 sessionId，没有完成态字段；成「已完成」即无契约猜测 |
| 收尾口径 | 仍 `exit=-1` + 结构化归因帧 | 完成态未知时按 exit 0 交付会把未完成工作算成完成 |
| 失败分类 | 独立 `gateway_disconnected`，**不进自动重派** | turn 可能已完成，重发即同一份工作再发一遍；分类仍独立于 `task_failure`，便于聚合 |
| 建议动作 | `manual_intervention` | 平台动作只有「重派/人工」两种；由值班按 session_id 判断是否续做 |
| 归因键 | 帧内只声明 `error_class`（分类名）；`error_kind` 只承载引擎行为码，不写 `retriable` | 重派闸门同时读两者，分类名混入 `error_kind` 会把行为码键变成第二套分类通道；重派与否由分类单点判（`failure_action`），帧不自称可重派 |
| 脱敏载体 | 帧内 `session_id` 掩码；done 不复用 `session_id` | done 的 `session_id` 语义是可续跑的真实会话 id（`oc_session_id`），同键异义会误导续跑 |
| 掩码披露口径 | 固定窗口（短前缀 + 短尾），可见位数不随 id 长度增长；隐藏段不短于可见段，留不出等长中间段的短 id 整串隐藏；位数本身 `<undecided>`，未定期间整串隐藏 | 掩码服务于跨日志对账，只需认前缀 + 尾部校验位；保留段按长度分档会让 7~16 字符的 id 露出近全长，与「隐藏中间段」相反。位数缺实测来源，见 `docs/issue-6741/pending-values.md` |
| 探测超时 | `HERMES_RESUME_PROBE_TIMEOUT`（默认 100s，与 `HERMES_INIT_TIMEOUT` 同值） | 与模块既有超时同口径 env 可配；失败收尾路径上取「env 值、任务剩余预算」较小值 |
| 归因文本上限 | 复用 `failure_info.MAX_MESSAGE`（env 可调） | 与落库上限同源，运营调低上限时帧内跟随 |

## 实现路径

1. `transient_retry.py`
   - `is_gateway_disconnect(text, data)`：`data` 里 `gateway*` 专用键按键名认定；
     `details` / `message` / `reason` / 裸 `gateway` 只按内容匹配签名（嵌套一层对象也看内容）。
   - `GATEWAY_DATA_TEXT_KEYS` 是「承载散文的载荷键」唯一清单，判定与断连原因取数共用。
   - `GATEWAY_DISCONNECTED` 分类独立，但**不进** `_RETRYABLE`；`classify_stream_failure`
     对该签名返回 `transient=False`（自动重派闸门），失败原因仍如实分类。
2. `hermes_acp.py`
   - `_gateway_disconnect_detail`：按 `GATEWAY_DATA_TEXT_KEYS` 取散文键，缺省回落
     `error.message`，落库前过 `redact_text`；不整段 dump `data`。
   - `_resume_gateway_turn`：发一次 `session/resume`，返回 `resume_failed` / `undetermined`；
     查询期间读消息线程丢弃到达的 `session/update`（不属于本轮输出）。
   - `_gateway_disconnect_outcome`：产出归因帧与 meta，`stream_execute` 与
     `_run_acp_session` 共用同一入口，不各写一份。
3. `failure_info.py`
   - 读写 `gateway_name` / `disconnect_reason` / `session_id` / `resume_outcome`；
     补偿路径同样透传。
   - `_gateway_fields` 只认分类为 `gateway_disconnected` 的帧（`session_id` 是通用键名）。
   - `_structured_frame_fields` 只以帧显式 `error_class` 覆盖文案推断，不拿 `error_kind`
     （行为码）反推失败分类。
4. 回归测试：`tests/runtime/test_issue_6741_hermes_gateway_disconnect.py`
   夹具用 Issue 现场载荷（`data.details`）+ resume 只回 sessionId 的响应形状。

## 风险
- resume 再次断连/超时：查询失败记 `resume_failed`，不改变收尾口径，原因落帧。
- 误判已完成：不再判定完成态，风险归零；代价是「实际已完成」的 turn 仍需人工确认。
- 重复劳动：分类不进自动重派，避免把可能已完成的工作再发一遍。
- 未定项：`<undecided: 需要 hermes/openGW session/resume 真实响应样本（完成/中断各一份）
  + 该字段登记进 ACP 契约文档>`，凭此才可重新引入完成态判定。
