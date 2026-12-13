# Issue #6542 — 实现方案

## 账本表选择

opencode 1.x 只写 `message`，2.x 只写 `session_message`，升级过程中的库可能两表并存
（V1Migration 复制历史消息）。因此：

1. `_opencode_message_tables()` 查询 `sqlite_master`，按 `session_message`、`message`
   顺序返回实际存在的表；缺表跳过。
2. 水位 = 两表 `MAX(time_created)` 的较大值。start 时两表都看过，因此迁移复制过来的
   历史消息时间戳不会越过水位，不会被当成本次用量。
3. 采集 = 两表分别按 `session_id` + 水位过滤后合并，按 `id` 去重（迁移同 id 复制），
   再按 `time_created` 排序。`session_message` 过滤 `type IN ('assistant','compaction')`——
   2.x 的 compaction 行（上游 `CompactionUsage`）自带该次压缩请求的 `tokens`/`cost`，
   只取 assistant 会让压缩调用少计；`message` 继续依赖 `tokens` 字段存在与否过滤非 assistant 行。
4. 单表读取失败只丢该表（逐表 try/except + warning），另一张表的消息仍计入。

## 水位失败语义

`_opencode_watermark()` 区分三种结果：`0`（账本无数据）、正数（基线）、`-1`（查询/结构错误，
基线不可知）。`-1` 时采集直接跳过（`log.warning`），不把水位当 0——否则全库历史消息都会被
算成本次用量（过量计数）。

## 字段映射

- 2.x：`data.model` 为 dict，模型取 `id`，provider 取 `providerID`（兼容 `provider`）。
- 1.x：模型取顶层 `modelID`，provider 取顶层 `providerID`。
- `tokens`（input/output/reasoning/cache.read/cache.write）与 `cost` 字段名两版一致。

## 可见性告警

`_report_llm_usage` 在 `finish()` 为空时：`done` 非空（任务确实执行）且
`usage_mode != "none"`（该引擎本应有账本）→ `log.warning("llm usage empty while task ran ...")`。
`none` 模式（codearts/cursor/dsh 等无 token 账本引擎）不告警，避免常驻噪音。

## 测试

`tests/insight/test_obs_llm_usage.py` 新增 2.x 用例：两表并存、assistant/compaction 过滤、
`data.model.id` 映射、同 id 去重、水位取两表最大值、水位查询失败时不重复计入历史。
现有 1.x 用例只建 `message` 表，验证回退路径不回归。用例由
`.github/workflows/lint.yml` 的 `Opencode ledger usage regression (issue #6542)` step
（`-k opencode`）在 CI 执行。
