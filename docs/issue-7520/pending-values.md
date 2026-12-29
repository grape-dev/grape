# Pending values — Issue #7520 / #7537

## 已定案：B2 合规 — 生产部署时必须设置以下 env 变量

代码不设硬编码默认值（B2 Critical 合规）。阈值纯 env 驱动，env 未设时
功能显式禁用 + INFO 日志（不是 fail-open，不是硬编码默认）。

### GRAPE_TEXT_INTEGRITY_* (Issue #7537, `src/domains/runtime/text_integrity.py`)

生产部署必须设置全部三个：

- `GRAPE_TEXT_INTEGRITY_MIN_LENGTH` — 最小非空白长度阈值
- `GRAPE_TEXT_INTEGRITY_QUESTION_RATIO` — '?' 占比阈值
- `GRAPE_TEXT_INTEGRITY_QUESTION_RUN` — 最长 '?' 连续游程阈值

env 未设 → `detect_mojibake_text` 返回 None（守卫未配置）→ 调用方
`assert_text_integrity` 记 INFO 日志后跳过检查。

### SWEEPER_TMP_IN_USE_* (Issue #7580, `src/domains/runtime/engine/cleanup.py`)

生产部署必须设置全部两个：

- `SWEEPER_TMP_IN_USE_SCAN_LIMIT` — /tmp 目录占用扫描条目上限
- `SWEEPER_TMP_IN_USE_FALLBACK_TTL_SECONDS` — 兜底回收 TTL

env 未设 → scan limit None（穷尽扫描）；fallback TTL None（保守判占用）。

### A2A_CROSS_PIPELINE_PENDING_LIMIT (Issue #7520, `src/domains/runtime/a2a_event_identity.py`)

生产部署必须设置：

- `A2A_CROSS_PIPELINE_PENDING_LIMIT` — 跨流水线在途事件数上限

env 未设 → `find_cross_pipeline_pending_a2a` 返回 {}（守卫未配置）→
调用方跳过跨流水线阻塞检查。
