# Issue #6840 方案设计

> 敏感信息声明：本文档不含任何真实 IP / 域名 / 密码 / 账号 / token（全部 `<xxx>` 占位符）

## 方案概述

把「可派发判定」与「澄清续跑」从事务性发送逻辑中前置，并收敛四处重复实现：

1. `chat.py` 新增 `_resolve_chat_dispatch_target(cfg, user, repo_key)`，统一解析
   backend / runtime_id / 执行模式，并在不可派发时返回结构化错误
   （`chat_config_unbound` / `no_usable_engine` / `no_remote_engine` / `ENGINE_UNCLAIMABLE`）。
   `/send`、`/send/stream`、`/send/async`、`/submit` 在写用户轮次与置 processing 之前调用。
2. `chat.py` 新增 `_task_conversation_clarify(conv, message, user)`：仅当
   `conv_type=task` 且 Issue 状态为 `awaiting_input` 时，调用抽取后的 clarify 核心；
   返回 `status=clarified|error`，调用方直接回执，不再启动 chat agent。
3. `issues.py` 把 `clarify_issue` 主体抽成 `clarify_reply_core(repo_key, issue_number, conv_id, message, user)`，
   路由与 chat 会话共用同一续跑实现（评论 + 会话写入 + 状态恢复 + `dispatch_issue_continuation`）。
4. 派发失败处理：`_enqueue_chat` 与各远端分支用 try/except 包裹 `enqueue_task`，
   空 tid 视为失败；立即写 `generate_status=3` 的 agent 错误消息并返回 error 态。
5. 前端：`/chat/submit` 返回 `status=clarified` 时展示“已作为澄清答复发送”；
   不可派发拒绝回执携带 `engine_guide=true`，前端据此追加任务中心引导链接（任务会话附 Issue 链接）。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 何时拒绝 | 写用户轮次/置 processing 之前 | 零空跑，避免 running 僵尸任务 |
| 澄清状态门 | 仅 `awaiting_input` | `pending_review` 是审核语义，不是澄清 |
| 不可派发判定 | backend 为空或解析引擎不可认领 | 不误伤无配置行的本机直连默认路径 |
| 失败回执 | agent 错误消息 + error 响应 | 前后端、跨机器 DB 兜底都能读到 |

## 影响模块

| 模块 | 改动类型 | 说明 |
|------|----------|------|
| src/domains/runtime/routes/chat.py | 修改 | 预检、派发失败回显、task 会话澄清分流 |
| src/domains/runtime/routes/issues.py | 修改 | clarify 核心抽取复用 |
| src/api/frontend/app/src/views/ChatView.vue | 修改 | clarified / 引擎错误引导 |
| src/api/frontend/shell/locales/{zh,en}/chat.json | 修改 | 错误文案 |
| tests/runtime/test_issue_6840_*.py | 新增 | 四条验收回归 |

## 风险

| 风险 | 缓解 |
|------|------|
| 预检与真实派发间引擎状态漂移 | 预检只做快速拒绝；派发失败仍秒级回显 |
| 会话回复与 webhook 评论双派发 | 复用 `dispatch_issue_continuation` 阶段守卫去重，busy 明确回执 |
| 无配置行的本机直连被误拒 | backend 可由本机引擎派生，仍视为可派发 |
## TDD 红阶段记录

- 红阶段（先写用例、实现前运行 `tests/runtime/test_issue_6840_chat_dispatch_clarify.py`）：
  - `test_submit_unbound_writes_no_running_turn` / `test_stream_unbound_writes_no_running_turn` 失败：不可派发时仍写入 `generate_status=1` 轮次且未返回 `error_code`。
  - `test_submit_empty_tid_immediate_error` / `test_submit_enqueue_exception_immediate_error` 失败：派发失败未秒级回写 error 终态。
  - `test_awaiting_input_reply_routes_to_clarify` 失败：task 会话回复未触发 clarify 续跑。
- 绿阶段（实现后）：`python3 -m pytest tests/runtime/test_issue_6840_chat_dispatch_clarify.py -q` → 17 passed。
