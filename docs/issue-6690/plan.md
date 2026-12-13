# Plan: Issue #6690

## 告警去重（kernel/release_guard_metrics.py）

`observe_blocked` 增加 `operation_kind` / `target_ident` 参数；告警分桶键为
`(branch, operation_key)`，`operation_key` 优先取结构化 `operation_kind`，缺省由
`operation` 文本前缀归一（`"issues comment #N"` → `issues_comment`）。

每桶维护独立事件时间戳队列与已告警标记：首次越阈发一条 ERROR（window_count 作字段），
同窗口后续拦截仅 INFO 采样更新计数；队列全部出窗即清零标记，窗口滚动后可再次告警。
全局 `_WINDOW` / `_BRANCH_WINDOW` 保留（`window_count()` 汇总口径不变）。

## 结构化传参与拦截日志归属（api/git_repo_api.py）

`_release_guard_reject` 新增 `operation_kind` / `target_ident` 形参，九处调用点逐一
传入（issues_create/update/close/comment、pulls_create/update/merge/comment）。
拦截日志（`release guard blocked ...`）补 `session_key` / `task_issue` / `target_ident`——
`pulls update` 跨单拦截的重试循环靠这行回溯来源会话与 PR 号。

## 无效号解析 keep asserting（domains/runtime/vcs/release_guard.py）

`resolve_session_task_issue` 以 `normalize_issue_ident` 判形态（替代 re.search 抠数字），
形态非法 → WARNING（reason=invalid_task_issue、session_key、target_ident）并返回 None。
数字形态再经 `_task_issue_card_exists` 探测本地 issue 卡表（只读路由与
`_read_task_issue_id` 同源：sqlite 快路径 / runtime 域路由）；无卡片 → 同样 keep asserting，
探测不可达 → 维持可解析旧口径。`#0`/`pr_*`/`autopilot-*` 占位口径不变。

## 测试

- kernel：单窗口单 ERROR + window_count 字段、operation 隔离、窗口滚动复位、
  operation_key 归一。
- runtime：形态非法/无卡片 keep asserting 告警归属、探测不可达 fail-open、
  拦截日志归属字段、cross-issue allow 不回归。
- 既有用例同步：告警阈值用例改同桶三连击；resolve 用例补探测桩。
