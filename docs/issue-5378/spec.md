# Spec: Issue #5378 — issues detail/pipeline 双 seq 域并存导致 stage 读数与真实流转不一致

> 目标分支：`weekly-mys` | 类型：Bug / P2 | 来源：Issue #5378 Spec（评论 206495650）

## 目标

为 `issues detail` / `issues pipeline` 出参补齐「读数域 + 读数时点」语义：顶层与
segments 标注 `seq_source`（live / archive / merged）、`as_of`、`latest_seq`；live
（events 表）与 archive（event.json 档案）并存时取消 archive 短路，改为默认跨域合并
或按 `seq_domain` 显式选择；detail 与 pipeline 共用同一组装助手，口径一致；读数域未
包含最新 live 事件时输出独立 `seq_domain_mismatch` 信号。

## 范围

### In Scope
1. `src/domains/runtime/routes/issues.py`：新增 `_pipeline_readout`，detail 与
   `/{number}/pipeline` 复用；顶层补 `seq_source` / `seq_sources` / `as_of` /
   `latest_seq` / `live_latest_seq` / `archive_latest_seq`。
2. `src/api/pipeline_status.py`：新增 `attach_seq_domain_mismatch`，与 #4902
   completion `mismatch` 分字段。
3. 可选 query `seq_domain=auto|live|archive|merged`（默认 auto：两域并存时合并）。
4. 文档：`help/api/11-issues.md`、`docs/openapi/11-issues.md` 同步域标注口径。

### Out of Scope
- 不改事件写入/派发逻辑（#3913 等独立单）。
- 不改前端渲染、长连接、时序存储。
- 不做历史数据回填（仅读侧口径）。

## 关键设计

| 决策 | 选择 | 理由 |
|---|---|---|
| 跨域处理 | 标注为主 + 默认合并视图 | 合并即满足「单次可判定」，各段保留 `seq_source` 可回溯 |
| archive 短路 | 取消，改自动合并/显式选择 | 原 `archive or events` 会让陈旧档案覆盖 live 流转 |
| mismatch 字段 | 新增 `seq_domain_mismatch` | 与 #4902 completion `mismatch` 语义分离 |
| 最新序号 | merged 取 live 最新；两域各自透出 | 两域序号独立，不可直接比大小 |

## 验收标准

- [x] `issues detail` 顶层含 `seq_source` / `as_of` / `latest_seq`，events 条目域标注齐全。
- [x] `issues pipeline` segments 标注 seq 域，与 detail 同数据源、同域选择规则。
- [x] live 与 archive 并存时不再 archive 短路，默认跨域合并，可显式选域。
- [x] 读数域不含最新 live 事件时输出 `seq_domain_mismatch` + reasons。
- [x] 复现 external-project#87：detail 单次读数即可判定 Issue→Coding 已发生。
- [x] 域标注口径写入 CLI reference / API 文档。
- [x] 现有测试与新增覆盖全部通过。