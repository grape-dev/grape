# Issue #6849 Spec：CloudWAF 418 拦截不再被静默 dropped

## 目标

内置 agent 的只读文件/命令结果经 `POST /api/runtime/tasks/{id}/messages` 上报时，
若命中 CloudWAF 自定义规则返回 HTTP 418，上报链路必须给出**可诊断的显式环境阻断**
事实，而不是把它当成可丢弃的批次失败。用户能看见：状态码、命中线索、受影响步骤，
以及「这些执行日志未被平台接收」。

## 现状

- `engine/client.py::report_messages` 把 400–499 中非 401/404/408/429 的状态统一抛
  `ReportBatchError`，418 落此分支。
- `engine/message_report.py::degrade_failed_batch` 对任意 `ReportBatchError` 先
  `split_resend` 二分拆批重发。418 是**内容型**拦截：拆批后每一半仍含同一段内容，
  必然继续 418，直到单条；全部失败后 `build_dropped_placeholder` 产出
  `{"dropped": true, "count": N, "reason": "http 418"}` 占位。
- 任务的执行日志因此静默缺失，任务仍以「完成」收尾，交付证据不完整无人察觉。
- 补充事实：`grape_waf_blocked_total` 这类环境阻断计数不存在，`/metrics` 上无该
  失败类别，只能事后 grep worker 日志。

## 期望行为

1. 418 从通用 4xx 拆出为专用错误（`WafBlockedError`，仍是 `ReportBatchError` 子类，
   既有 `except` 不失效）。
2. 418 降级**不拆批**（拆批对内容型拦截无效且放大请求量），直接产出显式占位：
   携带状态码、响应头命中线索、受影响消息类型分布与步骤名，`dropped` 不再为真。
3. 占位本身若再次 418，退到最小占位（不含任何原始内容），保证「被拦截」事实必达。
4. 418 计入环境阻断统计（`grape_waf_blocked_total{status,source}`）并可告警。
5. 易被拦只读路径给出明确放通结论（见下节）；本仓不修改 WAF 规则。

## 只读路径与放通结论

被拦请求是**发往平台入口**的上报请求与只读内容读取，规则匹配的是请求/响应内容，
不是路径白名单：

| 场景 | 被拦原因 | 本仓结论 |
|------|---------|---------|
| `bash` 执行 `grep` 扫描 `cmd`/`config`/`deploy/compose/config.yaml.template` | 工具输出含疑似凭据/敏感串，命中内容型规则 | 本仓改为**摘要上报**（工具名/类型分布/长度），不再原样重发；完整输出保留在 worker `journalctl`，可达性写在占位里 |
| `contents` 读取 `.github/workflows`、`application.yml` | 只读内容含 `secrets`/`password` 等键值，命中同一内容规则 | 同上：不重发原文，显式标注为环境阻断 |

WAF 规则放通属环境配置：需运维按「平台自身 worker 的只读请求」收敛规则（可识别
UA / 来源 IP / 规则 ID），并回报命中规则。本仓提供命中线索（`server`、`x-waf-*`、
`x-request-id`）供运维定位，不通过代码绕过 WAF。

## 验收标准

- [x] 418 不再以 `dropped=true` 静默丢弃，任务结果含状态码与命中线索
- [x] 受影响步骤（消息类型/步骤名）在任务结果中可见
- [x] 418 计入环境阻断统计并可触发告警
- [x] 易被拦只读路径有摘要降级，并给出明确 WAF 放通结论
- [x] 既有测试通过，新增测试覆盖 418 分支且与 413 区分
