# Issue #6767 需求文档（spec）

## 目标

为定时错误日志巡检引入「问题签名指纹库」：把 W/E 日志消息归一化为稳定 signature，
持久化 `signature → issue_number` 映射，使已被既有 issue 覆盖的错误族不再逐条聚类判重、
不再重复建单。

## 范围

- signature 归一化：去 trace_id/uuid/runtime_id/URL/query/时间戳/数字，保留错误码与模块前缀。
- 指纹库表：`signature`、`issue_number`、`first_seen`、`last_seen`、`recur_count`、
  `baseline_rate`、`windows_seen`、`source`、`updated_by`。
- 单窗判定：已映射只累计复发；未映射进入新建候选；本窗计数超基线阈值触发突增告警；
  每轮输出「跳过 N 族 / 新建 M 条 / 告警 K 条」自证统计。
- 巡检循环：按窗口聚合 `obs_log` 的 W/E 消息并落指纹库。

## 范围外

- 不修复各错误族自身的业务缺陷。
- 不改 Loki 采集链路，不解决 24h 流式查询 502。
- 建单与历史 issue 检索仍由调用方执行；本模块提供判定结果与映射回写入口。

## 验收

- 同族不同 trace_id/uuid/runtime_id/URL/数字产生同一 signature；不同错误码不合并。
- 新 signature 首窗进入新建候选；回写映射后同族后续窗口只累计复发。
- 某族本窗计数 > 基线阈值时触发突增告警。
- 每轮输出「跳过 N 族 / 新建 M 条 / 告警 K 条」统计。