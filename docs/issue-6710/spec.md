# Spec: 飞书卡片发送永久不可达的错误码分类与可观测（Issue #6710）

## 问题

`FeishuAsync.send_card_raw_to_chat` 对飞书返回的非 0 code 只记 `WARNING`：
230013（Bot has NO availability to this user）、230002（Bot/User can NOT be out of the chat）、
230001（Invalid receive_id）与瞬时抖动同级处理。

后果：

- 同一不可达收件人按卡片发送频次反复重试（实测 24h 内 `code=230013` WARNING 234 条，约 20 条/小时）；
- `messages_failed` 只在抛异常的分支自增，非 0 code 的失败不计入，IM 健康指标失真；
- 收件人没有终态记录、没有一次性的 ERROR 升级，飞书侧修复动作（把应用可用范围/发布覆盖该用户）无人知晓。

## 目标

1. 永久不可达错误码与非 0 的瞬时错误分开分类。
2. 所有非 0 code 失败计入 `messages_failed`；永久不可达额外计入 `messages_unreachable`。
3. 每个 `(bot, receive_id)` 只保留一条终态记录、只打一条 ERROR（含用户、bot、错误码、修复指引），并进入 >= 6h 长退避，期间不再发送。
4. 成功发送时清除终态记录（收件人恢复后自动解除）。
5. 24h 内 `code=230013` WARNING 归零。

## 范围

- `src/domains/runtime/im/feishu_async.py`：`send_card_raw_to_chat` / `send_card_to_chat` 的错误码分类、指标、终态与长退避；`BotMetrics`、`health_check`。
- `src/domains/runtime/im/engine/metrics.py`：`messages_unreachable` 计数与快照键。
- `src/domains/runtime/im/engine_wiring.py`：`_send_card` 把同一投递的不可达终局转记到引擎侧计数。

## 计数与存储口径

- **一次投递计一次**：`messages_failed` / `messages_unreachable` 以一次 `send_card_*` 调用的终局为准。回落成功的投递不计失败、不计不可达、不发 ERROR；回落失败才计一次失败，且仅当终局是永久不可达码时额外计一次不可达。回落目标已处于退避时整次投递按终局处理：跳过 `chat_id` 请求、不重复计失败/不可达。引擎侧通过 sender 的终局回调同口径转记，不自行反读 sender 内部结构。
- **终态按 `receive_id`**：永久不可达按 `(bot, receive_id)` 记终态并进入 6h 退避；230013 是用户级，写终态时一并覆盖同一投递的 `fallback_open_id`，避免下次改投重发；每个本次新写终态的收件人各打一条 ERROR。
- **进程内存口径**：终态与计数仅存于 `BotMetrics`（进程内存），不落库；进程重启后终态清空、计数从零重新累积，退避需重新建立。Issue 建议的 `chat_unreachable` 持久化表不在本单范围，留作后续需求；本单的验收（WARNING 归零、单条 ERROR、指标可见）不受此影响。

## 不在范围

- 飞书开放平台侧的应用可用范围/发布配置调整（人工动作）。
- `chat_unreachable` 持久化表与重启后终态恢复。
- #6607 的收件人解析 `int()` 异常；其它 IM 渠道的同类改造。

## 验收

- [x] 230013/230002/230001 归为永久不可达：写终态、长退避，期间不再对同一 `receive_id` 发请求。
- [x] 230013（用户级）不再换 open_id 重发（同一用户同样不可达）；230002/230001（id 级）保留换 id 类型回落的既有行为。
- [x] 非 0 code 均计入 `messages_failed`；永久不可达额外计入 `messages_unreachable`（bot 指标与引擎指标同口径）。
- [x] 每个不可达收件人一条终态记录 + 一条 ERROR。
- [x] 成功发送清除终态记录。
- [x] 现有测试通过，新增测试覆盖分类、计数、单次 ERROR、退避与恢复。