# Issue #6840 需求：chat 任务派发真实性与澄清通道统一

> 敏感信息声明：本文档不含任何真实 IP / 域名 / 密码 / 账号 / token（全部 `<xxx>` 占位符）

## 背景

用户反馈（gallery #1008，两次复现）：在 Issue 会话/评论中回答澄清问题后，系统登记了
chat 任务（`chat_fd05a943ae83`、`chat_bf7d910206e8`）却从未真正派发，任务长期 `running`、
无 progress，约 30 分钟后被看门狗判为 error；Issue 仍停在 `awaiting_input`，用户全程无感知。
根因是发送入口在写入 `generate_status=1` 的用户轮次、把 Issue 置 processing 之后才校验
chat 配置与引擎可用性，失败时既不回显、也不撤销空任务。

## 目标

- chat 配置不可派发（无 backend / 无可用引擎 / 目标引擎不可认领）时，发送入口同步拒绝：
  不写 `generate_status=1` 的用户轮次，不登记 running 空任务。
- 派发失败（`enqueue_task` 异常或返回空 tid）在秒级以 error 终态回显失败原因。
- Issue 处于 `awaiting_input` 时，task 会话回复等价 `POST /api/issues/{id}/clarify`：
  发表评论、写入任务会话、`awaiting_input → processing`、创建 clarify 续跑事件。
- 前端展示可读错误文案与替代应答入口（任务中心 / 任务会话）。

## 范围

### In Scope
- `src/domains/runtime/routes/chat.py` 的 `/send`、`/send/stream`、`/send/async`、`/submit`。
- `src/domains/runtime/routes/issues.py` clarify 续跑核心抽取为可复用函数。
- `src/api/frontend/app` 与 `shell/locales` 的错误文案、clarified 回执与引导。
- 回归测试覆盖 unbound / 无引擎 / 派发失败 / 会话续跑。

### Out of Scope
- 引擎探活算法、设备侧可用性事实。
- 库表结构变更。
- 飞书/微信/Slack 等渠道消息链路。

## 验收标准

- [x] chat 配置不可派发时发送入口同步返回可读错误，DB 不产生 `generate_status=1` 的轮次，
      不产生 running 空任务。
- [x] `enqueue_task` 异常或空 tid 时 ≤5s 返回 error 态与原因，不依赖 30 分钟看门狗。
- [x] Issue `awaiting_input` 时 task 会话回复等价 clarify：状态转 processing 并产生续跑事件。
- [x] 前端展示替代应答入口与错误文案。
- [x] 现有测试通过，新增用例覆盖以上四条。