# Issue #8110 / #6470 — Plugin probe args limits（待决策数值）

`PLUGIN_MARKET_PROBE_ARGS_MAX_ITEMS` 与 `PLUGIN_MARKET_PROBE_ARG_MAX_CHARS` 是探测 args 的可选上限：
未设置时不禁用探测、仅保留受信字符集与代码执行原语拒绝；内容本身不截断/不截断字符。两个数值
均缺少五源依据，标为 `<undecided>`，不得视为最终阈值。

| 环境变量 | 当前默认 | 状态 | 需要的测量/依据 |
|---|---|---|---|
| `PLUGIN_MARKET_PROBE_ARGS_MAX_ITEMS` | 未设置（不限制） | `<undecided: 需要真实插件 manifest 的 args 条目数分布与探测内存/argv 预算>` | 采集插件市场 manifest 的 args 条目数 p50/p95/p99/max，并测量探测进程的 argv/内存占用 |
| `PLUGIN_MARKET_PROBE_ARG_MAX_CHARS` | 未设置（不限制） | `<undecided: 需要真实插件 manifest 的单条 args 长度分布与请求/命令行预算>` | 采集单条 arg 长度分布与 JSON 请求体/命令行长度上限，评估截断或拒绝阈值 |

在取得来源前不写入无来源的固定上限；契约 `contracts/plugin.schema.json` 仅保留字符集 pattern，
运行时由 `validator._probe_args_unsafe_reason` 按部署 env 可选收紧。