# Spec: Issue #6741 — hermes 网关断连（turn 结果未知）的归因与收尾口径

> 来源：Issue 评论中的 Issue Agent Spec（评级 ready）；本文件为开发侧存档，验收以 Issue 评论 Spec 为准。
> 本版按复审结论收窄：**turn 完成态不可判定**（依据见下），因此不产出「已完成」结论。

## 目标
hermes ACP 网关断连（`stop_reason=error`，`Gateway disconnected; turn outcome is unknown`）
不再被判为普通任务失败：按网关原文先做一次 `session/resume` 查询，把「查询结果」与
「断连归因」结构化落库，使值班能按类聚合、定位到具体 worker 网关，并按 `session_id`
决定是否续做。

## 事实依据（完成态为何不可判定）
- Issue #6741 现场载荷：JSON-RPC `error.data` 为 `{"details": "Gateway disconnected;
  turn outcome is unknown. Resume the printed session ID to check whether it completed
  or was interrupted; do not resend the work."}`，除该文本外不含任何状态字段。
- 仓内 ACP 能力矩阵（`docs/issues/hwcloud-runtime-acp-design.md`）记录 hermes 的
  `session/resume` **不带历史回放**，只续接会话；Issue #6187 的接口约定同样只约定
  「不报错 + 回 sessionId」。响应里没有上一 turn 的正文/收尾记录，也没有
  `pending` / `prompts` / `running` 之类字段。
- 结论：在拿到 hermes/openGW 的真实 `session/resume` 响应样本（完成/中断各一份）之前，
  任何「turn 已完成」的判定都是无契约支撑的猜测，本单不实现该判定。

## 现状（根因）
- `hermes_acp.py` 对 `stop_reason=error` 一律 `exit_code=-1`，且断连证据只被拍平成文案。
- `engine/transient_retry.py` 的瞬时特征表不含该签名，任务落 `manual_intervention`，
  `failure_info` 也不保留网关名与断连原因，无法定位到具体 worker 网关。

## 成功标准
- 断连识别走结构化载荷：现场 `error.data.details` 载体命中，通用键按内容判、不按键名判。
- 断连后只做一次 `session/resume` 查询，不重发 `session/prompt`。
- 收尾按 exit -1 走失败归因，`error_class=gateway_disconnected`，`resume_outcome`
  如实记 `undetermined` / `resume_failed`。
- 该分类不进自动重派（turn 可能已完成，重发即重复劳动），建议动作为人工介入。
- `failure_info` 可读出 `gateway_name` / `disconnect_reason` / 脱敏 `session_id` /
  `resume_outcome`；非网关失败帧不被写成网关归因。
- 回归用例覆盖上述路径，现有测试通过。

## 范围
- In：`src/domains/runtime/agents/hermes_acp.py`（断连查询与归因帧）、
  `src/domains/runtime/engine/transient_retry.py`（判据与分类）、
  `failure_info` 字段读写、`src/domains/runtime/agents/sandbox/wrappers/acp_wrapper.py`
  （拍平文案与日志的私有 id 与 `hermes_acp` 同口径收口——验收 5 覆盖任务 `errors` 通道，
  沙箱 PTY 路径经该 wrapper 产出同一字段）、回归测试。
- Out：不重发 `session/prompt`、不判定 turn 完成态、不自动重派/重跑任务、
  不改沙箱调度、不处理 gateway 进程自身重连治理。

## 验收
1. 现场载荷（`details` 载体）能被识别为断连；无关 `details` 不被误判；
   裸 `gateway` 这类容器键不带断连签名时不判断连，`gateway*` 专用键按键名认定。
2. 断连后只发一次 `session/resume`、不重发 `session/prompt`。
3. 收尾 `exit=-1` + `error_class=gateway_disconnected` + `resume_outcome=undetermined`
   （resume 请求失败时为 `resume_failed`），不给出「已完成」结论。
4. 该分类 `failure_action=manual_intervention`（不进自动重派）。
5. `failure_info` 可读出 gateway_name、disconnect_reason、脱敏 session_id、resume_outcome；
   `disconnect_reason` / `message` / 任务 `errors` 均不携带 `error.data` 里的私有 id
   （`gateway_session_id` 等），断连日志同样只出现已掩码的 id；
   脱敏 `session_id` 的可见位数不超过 id 全长的一半，且不随 id 长度增长。
6. 新增回归用例，现有测试通过。

> 原 Spec 的「turn 已完成 → exit 0 + `recovered_by_resume`」一条，因事实依据缺失显式撤回；
> 重新引入的前提：拿到真实 resume 响应样本并登记进 ACP 契约文档。
