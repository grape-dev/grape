# Issue #8155 待决策数值（pending-values）

登记来源：PR #5477 复审（QA/架构守护 B2 Critical）——来源仓归档流式读取分块大小
`_ARCHIVE_STREAM_CHUNK_BYTES = 64 * 1024` 缺少五源依据。按五源口径登记为待决策占位；
该值仅影响流式读取粒度，不改变安全限额判定。

已拍板复用（不重复定义）：下载总量、解压总量、条目数、重定向跳数直接引用
`src/kernel/archive_limits.py`（Issue #8037 维护人 2026-12-28 拍板，支持环境变量覆盖）。
单文件上限由 `TARBALL_MAX_EXTRACT_BYTES` 派生（单个成员不可能合法超过解压总量预算）。

五源（项目实测 / 厂商默认值 / 标准·RFC / 明确业务要求 / 经验值+复核条件）不成立时，
数值必须登记为 `<undecided>`，不得写成最终值；改值前先补测量或由维护人拍板。

## 待决策数值

| 环境变量 / 常量 | 位置 | 当前默认值 | 状态 | 缺的证据 |
|---|---|---|---|---|
| `_ARCHIVE_STREAM_CHUNK_BYTES` | `src/domains/mgmt/plugin_market/source_consistency.py` | `64 * 1024` | `<undecided>` | 缺来源仓归档流式读取在不同分块大小下的内存峰值与吞吐实测；当前沿用 `safe_zip._READ_CHUNK` / `source_fetch._READ_CHUNK_BYTES` 的 64 KiB 流式步长惯例 |
