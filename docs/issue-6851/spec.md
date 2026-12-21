# Issue #6851 Spec：派发层按真实事件来源统一注入 DEVOPS_EVENT_TYPE

来源：Issue #6851 评论 210249108（Spec v1.1，运行域-任务编排专用开发流水线接收版）。本仓为平台服务端派发层实现；技能侧「按 events 反推入口」保留为降级读法。

## 目标
任务派发层按真实事件来源，为所有任务类型统一注入 `DEVOPS_EVENT_TYPE`，运行侧不再依赖 `issues detail` 反推入口。

## 现状
- `a2a_event` 直派路径已由 #6190/PR #3694 修复并实测生效。
- 残留：会话（chat / 会话派发）任务 env 空串；跨引擎（opencode/hermes/codearts/atomcode/aishell）口径未完全统一。
- 缺值时运行侧静默降级，仅靠 events 反推，存在 `event_type` 判定失效连带身份判定错位风险。

## 期望行为
1. `issue_opened` / `issue_comment` / `a2a_event` / `autopilot_event` / 会话 chat 派发 / 定时任务，全部按真实事件来源注入；direct 与 worker（入队/重派）同源同口径。
2. 会话（chat）任务按内在来源（会话消息）注入，避免身份判定错位。
3. 缺值不再静默：输出可检索结构化告警（含任务/事件定位）。
4. 任务启动日志记录 env 键集合（不含敏感值）。
5. 技能侧兜底读法保留为降级路径。

## 影响范围
- `src/domains/runtime/agents/executor.py`（`_assemble_env` / `_apply_runtime_env_contract` / `_stream_acp`，跨引擎共同路径）
- `src/domains/runtime/pipeline/event_pipeline.py`（事件管线派发入口 `_enqueue_pipeline_task` / `create_direct_task`）
- `src/api/chat_session_env.py`（会话 env 组装）
- `src/domains/runtime/im/vod_handler_async.py`（VOD 会话派发）

## 验收标准
- [ ] `a2a_event`、会话派发、`issue_opened`、`issue_comment`、`autopilot_event` 五类入口 `DEVOPS_EVENT_TYPE` 均非空且等于真实事件类型
- [ ] 缺值时有可检索明确告警（含任务/事件定位），不再静默降级
- [ ] 任务启动日志可查到 env 键集合（无敏感值泄漏）
- [ ] 会话任务路径有回归测试（注入存在性 + 取值正确性）
- [ ] 跨引擎采样无 `DEVOPS_EVENT_TYPE` 缺失告警

## 优先级
P1（重要）：运行环境契约缺失，影响所有依赖事件类型判断的流水线技能入口分支。

## 目标分支与交付
- 开发基准分支 `weekly-mys`（base 快照 `605100679ec2838455ae9dc640239a97454b479f`）
- 开发分支 `feat/issue-6851`，以 PR 合入 `weekly-mys`