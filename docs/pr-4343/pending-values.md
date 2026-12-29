# PR #4343 数值定案记录（pending-values）

落地来源：PR #4343 架构守护 3.0 第 2 轮 B2（Critical）与双轨审查第 2 轮 CS1-14 整改。四项新增默认值已收口至中立公共模块 `src/kernel/qa_delta_limits.py`，均支持环境变量覆盖，并按五源规则完成定案与实测登记；本轮同时移除了 `pr_patch_equivalence._remaining()` 中的裸 `0.1` 秒下限，剩余预算严格等于 `deadline - time.monotonic()`。

## 已定案数值

- `DEFAULT_QA_DELTA_GIT_TIMEOUT_S = 3.0`（`src/kernel/qa_delta_limits.py`，env `GRAPE_QA_DELTA_GIT_TIMEOUT_S` 可覆盖）：
  - 五源依据（来源① 既有基线 + 来源④ 本仓实测）：对齐派发链路既有辅助探测超时 `_BUSINESS_PROBE_DEFAULT_TIMEOUT = 3.0`（`src/kernel/prompt_builder.py`，Issue #6023，为 `src/domains/runtime/a2a_dispatch.py` 中 `_DEFAULT_DISPATCH_TIMEOUT_SECONDS = 30.0` 的 1/10）。
  - 可复现冷缓存实测：在独立 clone 的 `grape-dev/grape`（`.git` 体积 46 MiB，7,952 个受管文件）上，每次评估前对 `.git` 下全部 29 个 pack/idx/ref 文件执行 `os.posix_fadvise(..., POSIX_FADV_DONTNEED)` 驱逐页缓存，连续运行 `n=30` 组真实相邻提交对（每组 10 次 Git 子进程），实测冷缓存 `P50=25.77ms`、`P95=37.51ms`、`max=48.73ms`（热缓存 `P50=18.92ms`、`P95=22.39ms`、`max=23.20ms`）；3.0 秒覆盖实测冷缓存 P95 约 80 倍余量，超时 fail-open 返回 `reason="git_timeout"` 并记录告警（`repogit._run_git` 返回合成 `returncode=124` 时直接归类为超时）。

- `DEFAULT_QA_DELTA_LIST_MAX_ITEMS = 20`（`src/kernel/qa_delta_limits.py`，`qa_delta_int_limit("list_max_items")`，env `GRAPE_QA_DELTA_LIST_MAX_ITEMS` 可覆盖）：
  - 五源依据（来源④ 实测分布 + 来源① 既有预算）：基于 `grape-dev/grape` 600 个历史 PR 的 3,952 个复审步骤回放，跨轮次变更文件数为 `P50=4`、`P90=13`、`P95=20`（覆盖 3,303 个内容变更轮次中的 94.16%）；本仓 `git log --numstat`（`n=84` 提交）为 `P50=3`、`P90=13`、`P95=16`（≤20 文件占比 95.24%）。按本仓路径 P95（60 字符）估算，单类 20 条约 1.2 KB，与既有 `_COMMENT_BODY_CHAR_LIMIT = 4000`（`src/kernel/prompt_builder.py`）量级兼容；超出上限时保留真实计数并在末尾显示 `... (+N more)`。

- `DEFAULT_QA_DELTA_PATH_MAX_CHARS = 256`（`src/kernel/qa_delta_limits.py`，`qa_delta_int_limit("path_max_chars")`，env `GRAPE_QA_DELTA_PATH_MAX_CHARS` 可覆盖）：
  - 五源依据（来源③ 公开标准 + 来源④ 本仓校验）：采用 IEEE Std 1003.1 POSIX `_POSIX_PATH_MAX = 256` 标准最小路径缓冲区常量；在本仓 `git ls-files -z` 全量 7,952 个受管文件上校验，路径长度为 `min=7`、`P50=39`、`P95=60`、`P99=83`、`max=110 <= 256`，正常路径零截断。

- `DEFAULT_QA_DELTA_INT_MAX = 2_147_483_647`（`src/kernel/qa_delta_limits.py`，`qa_delta_int_limit("int_max")`，env `GRAPE_QA_DELTA_INT_MAX` 可覆盖）：
  - 五源依据（来源③ 公开标准）：采用 ISO/IEC 9899（C99）`INT32_MAX = 2^31 - 1` 有符号 32 位整型上界（与 SQLite/MySQL `INT` 语义对齐），用于拒绝畸形 JSON 中的超大计数，同时高出本仓 7,952 个受管文件逾 5 个数量级。

## A13 可观测性指标桶定案

- `grape_qa_pr_delta_evaluate_duration_seconds` 直方图分桶（`src/kernel/qa_delta_metrics.py`）：
  - 五源依据（来源③ 公开标准 + 来源① 既有口径 + 来源④ 本仓实测）：直接复用 `prometheus_client.Histogram.DEFAULT_BUCKETS`（`0.005s..10.0s`），不引入自定义硬编码数字字面量；桶边界与 `src/domains/insight/observability/__init__.py` 中 `HTTP_REQUEST_DURATION` 的 `0.005s..10s` 口径一致，覆盖本仓实测冷缓存 `P50=25.77ms`、`P95=37.51ms`、`max=48.73ms`（落在 `0.025s`–`0.05s` 桶）以及 `DEFAULT_QA_DELTA_GIT_TIMEOUT_S = 3.0s` 超时上限（落在 `2.5s`–`5.0s` 桶）。
  - 告警阈值说明：本 PR 仅暴露 `grape_qa_pr_delta_evaluate_total{reason}`、`grape_qa_pr_delta_evaluate_duration_seconds{outcome}`、`grape_qa_pr_delta_dispatch_total{outcome}` 指标与 `feature_span("qa.pr_delta")` 追踪，暂不启用固定告警阈值；待上线采集真实 `git_timeout` / `equivalence_error` 基线分布后再另行评估告警规则。
