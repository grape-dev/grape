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
   - `BotMetrics` 新增 `messages_unreachable`、`unreachable_targets`（`receive_id -> {code, reason, at, until}`）与 `record_unreachable` / `unreachable_until` / `clear_unreachable`；`to_dict` 带出。
   - `FeishuAsync._record_send_failure`：非 0 code 统一记账（`messages_failed` / `last_error` / 分类 / 首次终态写 `ERROR`），返回 reason，瞬时错误沿用 `WARNING`。
   - `send_card_raw_to_chat`：入口按终态退避跳过同一 `receive_id`（不再发请求、不再打 WARNING）；230013 终止整次调用，其它 code 继续换 id 类型；成功清除终态。
   - `send_card_to_chat`：复用同一记账函数，成功清除终态。
   - `health_check` 增加 `total_messages_unreachable` 与 `unreachable_targets`（按 bot）。
2. `engine/metrics.py`：`messages_unreachable` 字段、`record_unreachable()`、`snapshot()` 的 `total_messages_unreachable`。
3. `engine_wiring.py`：`_send_card` 在 raw/`send_card_to_chat` 返回空时，若 `ctx.metrics.unreachable_targets` 命中所用 `receive_id`，计入引擎侧 `messages_unreachable`（按投递尝试计，与 `messages_failed` 同口径）。

## 测试 seam

`FeishuAsync` 的 HTTP 会话（`_get_session`）+ `_ensure_token` 是可替换的既有 seam，
测试在 `send_card_raw_to_chat` / `send_card_to_chat` 的公开返回值和 `BotMetrics` 上断言，
不触碰内部请求构造细节。