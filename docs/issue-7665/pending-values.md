# Issue #7665 待决策数值（pending-values）

## pending：NOTIFY_DEGRADED_DEDUPE_WINDOW_SECONDS

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/insight/observability/notify_degraded.py` |
| 代码默认 | `None`（env 未设时禁用聚合，每条降级独立落库） |
| env 变量 | `NOTIFY_DEGRADED_DEDUPE_WINDOW_SECONDS` |
| 生产部署 | **必须设置**（B2 Critical 合规） |
| 五源状态 | `<undecided: 需实测降级通知频率与 Grafana 看板窗口对齐验证>` |
| 测量需求 | 统计生产环境同 Issue+原因+kind 的降级通知实际频率，确定聚合窗口是否应为 3600s |

**未定案**。代码不设硬编码默认值（B2 Critical 合规）。阈值纯 env 驱动，env 未设时
为 `None`（禁用聚合，每条降级独立落库，安全但可能产生重复时间线事件）。生产部署
必须设置此 env 变量。
