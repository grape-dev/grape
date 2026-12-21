# Spec: Issue #6690 — RELEASE_GUARD_ALERT 窗口级去重 + 无效任务 Issue 号解析 keep asserting

## 目标

- 同一 `(branch, operation)` 每 900s 窗口最多 1 条 `RELEASE_GUARD_ALERT` ERROR，拦截计数作字段随告警输出；窗口滚动后可再次告警。
- `agent_tasks.issue_id` 的解析复用 `src/kernel/issue_ident.py` 唯一判据：形态非法或本地无卡片的号在解析阶段 keep asserting，按 originating task（session_key）落结构化告警，不再冒充任务 Issue 参与断言。
- `pulls update` 等跨单拦截日志补 originating task（session_key / 任务 Issue）与目标号，支撑误写来源复盘。

## 范围

- `src/kernel/release_guard_metrics.py`：告警窗口按 `(branch, operation_key)` 分桶去重。
- `src/api/git_repo_api.py`：`_release_guard_reject` 接收结构化 `operation_kind` / `target_ident` 并透传给指标；拦截日志补归属字段。
- `src/domains/runtime/vcs/release_guard.py`：`resolve_session_task_issue` 复用 issue_ident 判据 + 本地卡片存在性探测。
- 不改 Prometheus 指标名与标签基数（`grape_release_guard_blocked_total{branch}` 不变）。

## 验收

- 连续 N>threshold 次拦截，同窗口 ERROR 条数恒为 1，告警体含 window_count；后续拦截仅以 INFO 采样更新计数。
- 不同 operation 的窗口互不污染：单一 operation 刷屏不再使其他 operation 报警。
- 形态非法的 `issue_id`（re.search 抠数字可命中的脏值）保留编号继续断言，WARNING 含 reason=invalid_task_issue + session_key + target_ident。
- 形态合法但本地无卡片（如路由串号落到的 #999999）同样保留编号继续断言；探测通道不可达（最小快照库无 issue 表）维持可解析的旧口径。
- 正常 cross-issue allow 放行路径与 `#0`/伪 id fail-open 口径不回归；现有测试通过 + 新增用例覆盖上述行为。
