# Issue #5453 · 流水线停滞提醒 需求文档

## 目标

让「流水线停滞」成为用户可感知、可行动的事件：停滞在 10 分钟内被识别、经用户可用渠道送达一次、
卡片可直接重派；渠道 paused 时降级并注明，不静默丢通知。

## 背景

平台主动推送只覆盖任务分配 / 待澄清 / 待审核三类；`completed 但未交接`、`结果含提问但未进
awaiting_input`、`运行中静默` 均不产生任何通知。同时渠道 paused 时通知被静默跳过，用户侧无感知。

## 范围

1. patrol 的 `no_handoff` / `stalled` findings 接入 Issue 归属人 IM（与既有 webhook 并存）。
2. 新增 `kind=stalled` 卡片元数据，并补齐 `runtime_stalled` / `runtime_blocked` 元数据。
3. 卡片含：标题 + Issue 链接、阶段、停滞时长、原因、问题原文（形态②）、事件详情、重派本阶段。
4. 形态②文本启发式：任务 completed 且 issue 非 awaiting_input/pending_review，结果文本像提问。
5. 渠道 MRU 优先 + paused 降级，降级事实写卡片 note 并落渠道健康记录。
6. 幂等：`event_key = {stage}:{episode}`（等价 `stalled:{repo}:{issue}:{stage}:{episode}`），
   同一停滞期只提醒一次，恢复后再停（新 episode）重新提醒。

## 非目标

- 不改失败率/红卡统计，不把停滞写成 `failed`。
- 不覆盖非流水线任务（chat/autopilot/PR 订阅）。
- 不新建第三套停滞判定或阈值配置。

## 验收

- [x] completed 未交接：10 分钟确认窗后归属人至少一个渠道收到 1 次提醒，卡片含四要素与重派入口。
- [x] 结果含提问未进 awaiting_input：同样提醒并附问题原文（≤200 字）。
- [x] 主渠道 paused：仍经其它已连接渠道送达，卡片注明降级，`record_degraded_delivery` 有记录。
- [x] 同一停滞期只提醒 1 次；恢复后再停重新提醒（新 episode）。
- [x] 停滞时间线 `status=running`，不写 `failed`。
- [x] 非流水线任务不产生该类提醒。
- [x] 现有测试通过 + 新增单测覆盖上述分支。