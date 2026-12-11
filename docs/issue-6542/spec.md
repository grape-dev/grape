# Issue #6542 — opencode 2.x token 用量采集恒为 0（Spec 摘要）

> 权威 Spec 见 Issue #6542 评论（Issue Agent 发布，评级 ready）。本文件仅记录本次
> 实现落地的规格摘要与代码落点。

## 缺陷

opencode 2.x 的 V1Migration 把新消息写入 `session_message` 表，旧 `message` 表不再更新。
`usage_collect.py` 的 `opencode_watermark` 模式仍只读 `message`：

- 水位基线停在旧表最后的 `time_created`；
- 按 session 查 `message` 永远查不到 2.x 新消息 → `finish()` 返回 `[]`；
- `agent.py::_report_llm_usage` 非 hermes 模式对空采集静默 return，平台用量恒为 0。

## 修复

| 层 | 落点 | 做法 |
|---|---|---|
| 账本读取 | `usage_collect.py::_opencode_watermark/_opencode_usage` | 同时识别 `session_message` 与旧 `message`；`session_message` 过滤 `type IN ('assistant','compaction')`（compaction 行自带压缩请求的 `tokens`/`cost`）；水位取两表 `MAX(time_created)`，查询失败返回 `-1` 并跳过采集而非归零；按 id 去重；单表读取失败只丢该表 |
| 字段映射 | 同上 | 2.x 读 `data.model.id` / `data.model.providerID`，1.x 回退顶层 `modelID` / `providerID`；压缩行无 model 时归 `unknown` 聚合；`tokens` / `cost` 字段不变 |
| 可见性 | `agent.py::_report_llm_usage` | 任务确实执行过（`done` 非空）且非 `none` 账本模式、采集为空时补 warning |
| 测试 | `tests/insight/test_obs_llm_usage.py` | 覆盖 `session_message` 读取、assistant/compaction 过滤、`data.model.id` 映射、跨表去重、水位及水位失败语义；`lint.yml` 新增 `-k opencode` step 在 CI 执行 |

## 验收对照

| Issue 验收项 | 本次覆盖 |
|---|---|
| opencode 任务出现 `llm usage collected` 且 tokens 非 0 | 采集读 `session_message`，`_opencode_usage` 产物非空即上报 |
| 台账可见用量 | `_report_llm_usage` 正常上报路径不变 |
| 单测覆盖新路径与字段映射 | `test_opencode_v2_adapter_reads_session_message_and_model_id` + `test_opencode_v2_adapter_counts_compaction_usage`（压缩请求 tokens/cost 计入） |
| 现有测试通过 | 旧 `message` 表单测继续通过（缺表自动跳过） |
