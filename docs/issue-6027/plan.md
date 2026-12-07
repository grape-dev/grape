# Plan: Issue #6027

## 根因
`_pipeline_readout` 在 live + archive 并存时直接 `archive_segments + live_segments` 拼接。
event.json 档案是写入时点快照，某条事件在档案中可能仍为 `running`，而其 seq 在 events 表
已推进到 `completed`/`failed`。拼接后同一 seq 出现两段（archive running + live 终态），
调用方（A2A 防重复判定）读到 `running` 误判「仍在进行」。`events list` 只读 live，故显示终态。

## 实现
1. `src/domains/runtime/routes/issues.py`
   - 新增 `_merge_live_authoritative_segments(archive_segments, live_segments)`：
     以 seq 为键，live 段整体替换同 seq 的 archive 段，archive 独有 seq 保留 `seq_source=archive`，
     同一 seq 至多一条。
   - `_pipeline_readout` 合并分支改用该助手（不再裸拼接）。
2. `src/domains/runtime/routes/events.py`
   - `list_events` 新增 `issue_number` query 别名；两参数同传且 `canonical_issue_ref` 归一后
     不一致 → 400；否则 `issue` 优先、缺省取 `issue_number`。
   - 更新 operation description 与 seq 参数描述。
3. 契约与文档
   - `src/api/frontend/shell/openapi.json` 增补 `issue_number` 参数（手工最小增量，避免无关漂移）。
   - `help/api/08-events.md`、`help/api/11-issues.md` 记录别名与状态权威来源。

## 测试
`tests/runtime/test_issue_6027_segment_status_alias.py`：
- 同 seq archive running + live completed/failed → detail/pipeline 只出一段且取 live 终态，
  与 events list 同值。
- archive 独有段仍以 `seq_source=archive` 透出。
- `issue` 与 `issue_number` 过滤等价（含 `#`/`##` 形态、PR 事件排除），同目标同传允许，
  冲突 400，`#0` 空结果。