# Issue #7718 需求文档

## 目标

`issues status get` 主状态优先反映当前在途派发（running/queued），历史失败降为
`last_failed_event` 附加字段并暴露当前事件 seq 与 `as_of`，重派后状态可回读刷新。

## 范围

- 在读面聚合中识别该 Issue 当前未终结的在途事件（pending/queued/dispatched/running），
  存在时主状态反映该事件状态；`completed`/`cancelled` 保持既有终态。
- 返回 `last_failed_event`（seq、状态、时间戳）、`inflight_event`、`current_event`、
  `current_event_seq` 与 `as_of`。
- 无在途派发时既有状态与失败读数不回归。
- 系统留痕事件不参与派发状态判定。

## 验收

- 历史 failed + 当前 running → 主状态为 running，同时可读到 last_failed_event；
- 重派新事件后 current_event_seq 与状态随之刷新；
- 无在途派发时 failed 状态与 last_failed_event 保持可用；
- 现有与 `issues status get` 相关测试通过。
