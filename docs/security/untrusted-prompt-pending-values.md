# Untrusted Prompt Boundary 待决策数值（pending-values）

落地来源：MR !4341 QA/架构守护 3.0 审查 B2（新增审计/扫描限额缺少数值来源）。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `AUDIT_TEXT_MAX_LEN = 500`（`src/domains/runtime/agents/common/audit.py`）：
  `<undecided: 需要单条审计记录可接受体积与请求/异常文本长度分布测量>`。
  当前 500 为临时工作值；`anonymize_text` 已保证截断后长度不超过 `max_len`。

- `AUDIT_TASK_ID_MAX_LEN = 200`（`src/domains/runtime/agents/common/audit.py`）：
  `<undecided: 需要任务标识最大长度规定或生产长度分布测量>`。
  当前 200 为临时工作值。

- `SCAN_HTTP_TIMEOUT_SECONDS = 60`（`scripts/scan_prompt_corpus.py`）：
  `<undecided: 需要语料扫描外部接口时延实测（大仓库分页 P99）>`。
  当前 60 为临时工作值；语料扫描脚本为仓库维护工具，非服务对外接口。

- `_UNTRUSTED_ATTACHMENT_NAME_MAX_CHARS = 300`（`src/kernel/prompt_builder.py`）：
  `<undecided: 需要附件名长度分布测量>`。当前 300 为临时工作值，过短会截断附件引用。

- `_UNTRUSTED_ACTOR_MAX_CHARS = 200`（`src/kernel/prompt_builder.py`）：
  `<undecided: 需要操作者显示名长度分布测量>`。当前 200 为临时工作值。

- `_UNTRUSTED_COMMENT_ID_MAX_CHARS = 80`（`src/kernel/prompt_builder.py`）：
  `<undecided: 需要评论 id 格式与最大长度契约/生产长度分布测量>`。当前 80 为临时工作值。

- `DEFAULT_MEDIA_ANALYSIS_MAX_CHARS = 100000`（`src/kernel/prompt_untrusted.py`，
  `src/kernel/prompt_builder.py` 以 `_UNTRUSTED_MEDIA_ANALYSIS_MAX_CHARS` 引用）：
  `<undecided: 需要媒体/OCR 分析文本长度分布测量与模型上下文预算评估>`。
  当前 100000 为临时工作值；必须不小于既有 2000 字符 clip 以保持原有截断语义。

- `DEFAULT_INLINE_FIELD_MAX_CHARS = 400`（`src/kernel/prompt_untrusted.py`）：
  `<undecided: 需要字段长度分布测量>`。takeover 的 `project_files` / `knowledge_files`
  路径注入已改为引用该常量，不再裸写 400；当前 400 沿用既有字段截断口径。

- `DEFAULT_HISTORY_ITEM_MAX_CHARS = 500`（`src/kernel/prompt_untrusted.py`）：
  `<undecided: 需要历史消息长度分布测量>`。takeover 原任务历史日志单条截断已改为引用该常量；
  当前 500 沿用既有回放长度口径。

- `POLICY_BLOCK_STDERR_MAX_CHARS = 500`（`src/domains/runtime/agents/executor.py`）：
  `<undecided: 需要 stderr 回执长度分布与事件体预算评估>`。用于云沙箱策略不可用/启动失败
  的 stderr 及错误回执截断，原三处裸写 500 已收敛到同一常量。

## 安全熔断与 LLM 预算数值登记（PR #5392 QA B2）

- `AlertEngine(max_stream_events=1000, max_stream_tasks=4096)`
  （`src/domains/runtime/agents/sandbox/alert.py`）：
  `<undecided: 需要流式事件量、并发任务数与内存上限实测>`。当前为临时工作值。

- `_BREAKER_RECORDED_MAX = 1024`（`src/domains/runtime/agents/sandbox/alert.py`）：
  `<undecided: 需要安全事件指纹基数与单任务内存上限实测>`。当前为临时工作值。

- `_FAIL_CLOSED_REASON_MAX_CHARS = 200`（`src/domains/runtime/agents/sandbox/alert.py`，
  `trip_fail_closed` 失败原因截断）：
  `<undecided: 需要失败原因文本长度分布测量>`。当前 200 为临时工作值。

- `_TASK_BUDGET_MAX_TRACKED = 4096`、`LLM_BUDGET_NOTIFY_TIMEOUT = 5.0`
  与 `GRAPE_LLM_PROXY_TASK_MAX_REQUESTS` 默认 2000、
  `GRAPE_LLM_PROXY_TASK_MAX_STREAM_BYTES` 默认 1GiB、
  `GRAPE_LLM_PROXY_TASK_MAX_TOKENS` 默认 128MiB
  （`src/domains/runtime/routes/llm_proxy.py`）：
  `<undecided: 需要正常/异常任务请求数、流式字节与 token 分布测量及业务限额要求>`。
  当前为临时工作值，均可经环境变量覆盖。默认 token 上限（128MiB）低于按字节上限
  折算的 token 数（1GiB/4），保证 tokens 维度可先于 stream_bytes 触发；两者均先于
  分派告警前以 tokens 维度判定。`LLM_BUDGET_NOTIFY_TIMEOUT`（控制面预算通知超时）
  当前为临时工作值，`<undecided: 需要控制面响应时延分布>`。

- `BUDGET_BYTES_PER_TOKEN = 4`（`src/domains/runtime/routes/llm_proxy.py`）：
  `<undecided: 需要目标模型 token 数与字节数分布实测>`。当前 4 为临时工作值；
  `tokens` 维度是依据 `stream_bytes` 的派生近似别名（`ceil(stream_bytes / 4)`），
  默认 token 上限与字节上限按此系数错开以消除「派生维度永不先触发」的配置误导；
  定案前可经 `GRAPE_LLM_PROXY_TASK_MAX_TOKENS` 独立调低触发。

- `BWRAP_KILL_GRACE_S = 1.0` 与 `BWRAP_KILL_POLL_INTERVAL_S = 0.02`
  （`src/domains/runtime/agents/sandbox/backends/bwrap.py`）：
  `<undecided: 需要进程退出时延分布>`。当前为临时工作值，代码中已使用同名常量。

- `MAX_COMMAND_NEST_DEPTH = 6`
  （`src/domains/runtime/agents/policy/guard/command_rules.py`）：
  `<undecided: 需要嵌套命令样本与解析耗时测量>`。当前为临时工作值；超限 fail-closed 拒绝。

- `MAX_COMMAND_CHARS = 256 * 1024`
  （`src/domains/runtime/agents/policy/guard/command_rules.py`）：
  `<undecided: 需要单条命令文本长度分布与解析开销测量>`。当前 256KiB 为临时工作值；
  超限 fail-closed 拒绝。

- A3/A4 性能目标（50tps 并发压测与 `<200ms` 延迟基准，含预算锁与流式转发路径）：
  `<undecided: 缺少压测与时延基准数据>`。
