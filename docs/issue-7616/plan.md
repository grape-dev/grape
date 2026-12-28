# Plan: Issue #7616

> **敏感信息声明**：本文不含真实 IP/域名/密码/账号/令牌（一律 `<xxx>` 占位；仓库名用 `<owner>/<repo>`）。

## 根因
`issues pipeline` 的段状态此前由 live 事件行与 archive event.json 快照各自产出，
同 seq 的 archive 快照可能停留在写入时点的 `running`；读取路径未统一声明状态来源与
读数时点，调用方在刷新窗口内读到陈旧段状态，误判仍有活跃事件。

## 实现
1. `src/domains/runtime/routes/issues.py`
   - 新增 `_apply_segment_status_authority(segments, live_segments, as_of)`：
     以 live 事件（events.status）建立 seq→status 索引；输出段同 seq 命中非空 live
     status 时状态一律取 events.status 并标 `status_source=events.status`；无 live
     对应或 live status 为空的归档历史段保留归档状态并标 `status_source=archive`；
     所有段写 `as_of`。
   - `_pipeline_readout` 生成单一 `as_of` 供顶层与段级共用，并在返回前应用上述口径。
2. `tests/runtime/test_issue_7616_pipeline_segment_status.py`
   - 终态刷新：running → completed/failed/skipped，下一次请求段状态即更新。
   - 快照残留：seq=289965（`<owner>/<repo> #198`）archive running + live completed
     输出 completed 且 `status_source=events.status`；detail 内嵌 pipeline 与 /pipeline 同口径。
   - 归档历史段：无 live 对应时保留 archive 口径，不伪造 completed，`status_source=archive`。
3. 文档
   - `help/api/11-issues.md` 补充段级 `status_source`/`as_of` 与 Issue #7616 口径说明。

## 范围边界
不改 events 写入/终态语义、不改防重复 A2A 判定算法；段状态为读时从 events 派生，
无需缓存刷新钩子，终态落库后下一次请求即生效。