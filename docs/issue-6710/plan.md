# Plan: Issue #6710 实现方案

## 分类口径

| code | 语义 | 处置 |
|------|------|------|
| 230013 | 应用可用范围未覆盖该用户（用户级） | 永久不可达：终态 + 长退避；本次调用不再换 id 类型重发 |
| 230002 | bot 不在该会话（id 级） | 永久不可达：对该 `receive_id` 写终态 + 长退避；换 id 类型仍可能成功 |
| 230001 | receive_id 非法（id 级） | 同上（保留 `send_card_to_chat` 现有的 open_id 回落） |
| 其它非 0 | 瞬时/未知 | 照旧 `WARNING` 并计入 `messages_failed`，可回落 |

## 改动

1. `feishu_async.py`
   - 模块常量 `FEISHU_UNREACHABLE_CODES`（code → reason）、`FEISHU_USER_UNREACHABLE_CODES`、`FEISHU_UNREACHABLE_BACKOFF_SECONDS`（6h）。
   - `BotMetrics` 新增 `messages_unreachable`、`unreachable_targets`（`receive_id -> {code, reason, at, until}`）与 `record_unreachable` / `note_unreachable` / `unreachable_until` / `clear_unreachable`；`to_dict` 带出。`record_unreachable` 只写终态与退避，不计数。
   - `FeishuAsync._record_send_failure`：单腿失败记账（永久码写终态、瞬时报 WARNING），是否计指标与 ERROR 由整次投递的终局统一裁决。
   - `send_card_raw_to_chat` / `send_card_to_chat`：逐腿 `_skip_backoff`（终态未到期跳过、打 DEBUG）；成功即清终态；整次投递失败计一次 `messages_failed`，终局不可达再计一次 `messages_unreachable` 并对本次新写终态的收件人各打一条 ERROR；回落成功不计失败/不可达、不发 ERROR；230013 用户级把同一投递的 `fallback_open_id` 一并写终态。
   - `send_card_to_chat`：chat_id 230001 且可回落时改投 open_id（chat_id 不算终态），回落后仍 230001 才在 open_id 写终态；无回落时 230001 即终态。
   - `health_check` 增加 `total_messages_unreachable` 与 `unreachable_targets`（按 bot）。
2. `engine/metrics.py`：`messages_unreachable` 字段、`record_unreachable()`、`snapshot()` 的 `total_messages_unreachable`。
3. `engine_wiring.py`：`_send_card` 调 sender 时传 `on_unreachable=engine._metrics.record_unreachable`，由 sender 在投递终局回调，引擎按同一次投递计同一类，不再反读 sender 内部 `unreachable_targets`。

## 终态存储口径

终态与计数仅存 `BotMetrics`（进程内存），进程重启归零、退避重新累积；不新增 `chat_unreachable` 表（见 spec「计数与存储口径」）。

## 测试 seam

`FeishuAsync` 的 HTTP 会话（`_get_session`）+ `_ensure_token` 是可替换的既有 seam，
测试在 `send_card_raw_to_chat` / `send_card_to_chat` 的公开返回值和 `BotMetrics` 上断言，
不触碰内部请求构造细节。