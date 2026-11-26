# Issue #4450 方案设计（Plan）

## 总体思路

查重异常分支从「401 之外一律 502 + 回吐原文」改为「按上游状态码分流 + 可降级」，指标/告警补齐，两处建单入口共用同一口径。

## 1. 上游状态码提取与分类（issues_center.py）

新增模块级 helper（靠近既有查重 helpers）：

- `_dedup_upstream_status(exc) -> int`：复用 `token_error.extract_http_status_from_exc`（`(NNN)` 形态，#343 契约），再按 `HTTP NNN` 正则兜底（对齐 `_vcs_error_map.upstream_status_code` 的双形态口径；不直接 import mgmt 路由模块，避免跨域分层违规）。无码返回 0。
- `_dedup_is_degradable(code) -> bool`：`code == 0`（超时/网络）或 `500 <= code < 600` → 可降级。
- `_dedup_retry_backoff_sec()`：降级前的一次退避重试间隔，env `DEDUP_RETRY_BACKOFF_SEC`（默认 1.0s，≤0 关闭重试直接降级）。
- `_dedup_recheck_delay_sec()`：降级建单后后台补查重延迟，env `DEDUP_RECHECK_DELAY_SEC`（默认 30s，给上游恢复 + webhook 回流留窗口）。

## 2. `create_task_via_issue`（API 建单）查重 except 分支重写

```
except RuntimeError as _dedup_err:
    _dedup_code = _dedup_upstream_status(_dedup_err)
    observe 指标（issue_create_dedup_failed{code}）
    log.warning(上游原文只落服务端日志)             # 防泄露 #383/#395/#4169
    401(用户) → 既有刷新重试/reauth_required 流程不变
    401(bot)  → 401 TOKEN_REJECTED_UPSTREAM，消息去掉上游原文，补 trace_id
    403       → 403 TOKEN_PERMISSION_INSUFFICIENT「Token 权限不足或非成员」+ trace_id
    429       → 429 + headers{Retry-After} + retryable
    nocode/5xx→ 退避重试一次 → 成功走原流程；仍失败 → _dedup_skipped=True 继续
                建单（issue_num=None），响应带 dedup_skipped=true + 原因
    404       → 404「仓库不存在或无权访问」+ trace_id
    其它 4xx  → 502 短提示（不回吐原文）+ trace_id
```

- `_trace_id` 生成上移到查重之前（原在建单段内），保证查重错误响应可携带；
- 降级成功建单后：`_schedule_post_create_dedup_recheck(...)`（asyncio.ensure_future + 任务集合，仿 `_knowledge_warm_tasks` 模式）。

## 3. 后台补查重（确认重复 → 自动关单 + 回链）

- `VcsApiClient.find_open_issue_by_title` 增加 `exclude_number=None` 端口参数（#4450 补查重钩子）：
  - `exclude_number` 非空时跳过标题缓存读、命中过滤掉 exclude 号、不写缓存；
  - 原因：台账（`ORDER BY id DESC`）与标题缓存都被本次新建单遮蔽，补查重必须找「新建之前就存在的另一单」。
- `_post_create_dedup_recheck_once(...)`（同步核心，线程卸载执行）：VCS 探针（带 exclude）→
  - 探测失败：`log.warning`，`status=recheck_failed`（下次 webhook/人工兜底）；
  - 未命中/仅自身：`status=no_duplicate`；
  - 命中另一同名单：`VcsApiClient.close_issue(新单)` + `post_issue_comment(新单, 回链原单)` → `status=duplicate_closed`。
- 双包装：async 路径 `asyncio.ensure_future` + `asyncio.sleep(delay)` + `to_thread`；onboarding 同步路径 `threading.Thread(daemon=True)` + `time.sleep(delay)`。

## 4. `create_standard_task`（onboarding 建单）同口径

except 分支同分类：401 → `code=401`（Bot Token 文案）；403 → `code=403`「Token 权限不足或非成员」；429 → `code=429` retryable；nocode/5xx → 降级建单（返回 dict 带 `dedup_skipped=True`）+ 后台补查重线程。返回 dict 均不再拼上游原文。

## 5. 指标与告警

- 新增 `src/kernel/issue_create_metrics.py`（仿 `comment_metrics.py` install 模式，kernel 不依赖 domains）：
  - Counter `grape_issue_create_dedup_failed_total`，标签 `code` ∈ {`401`,`403`,`429`,`4xx`,`5xx`,`nocode`}（枚举控基数）；
  - `observe_dedup_failed(code)`：未安装收集器时 no-op；归一函数 `normalize_dedup_fail_code`。
- `src/domains/insight/observability/__init__.py` 启动时 `install(registry)`（/metrics 带出）。
- `deploy/alerts.yml` 新增 `GrapeIssueCreateDedupFailed`：`sum by (code) (increase(grape_issue_create_dedup_failed_total[1h])) > 3`，for 5m，warning。

## 6. 影响面与回归防线

| 改动点 | 守卫 |
|---|---|
| `create_task_via_issue` 查重分支 | 既有 #3349/#3427 测试全绿；新测试锁 403/429/降级/无原文泄露 |
| `create_standard_task` | `test_onboarding_standard_task.py` 全绿 |
| `find_open_issue_by_title` 加参 | `test_d36_dedup_port_adapter.py`/`test_issue_3349_dedup_offload.py` 全绿（参数有默认值，存量调用不变） |
| 指标模块 | 新测试：install → observe → 值/标签可读 |
| 顺带修复 | `test_issues_api.py::test_create_dedup_401_github_bot_token_message` 基线即失败（#3427 后 setup 过期 + 断言停在旧 502 契约），随本单修复为 401 契约 |

## 7. 测试设计（tests/runtime/test_issue_4450_dedup_error_mapping.py）

- T1 A1：查重 403 → HTTPException 403 + `TOKEN_PERMISSION_INSUFFICIENT` + trace_id；detail 不含上游原文（json dumps 后不含 `403 Forbidden`/`error_message`）；上游原文进服务端日志。
- T2：查重 429 → 429 + `headers["Retry-After"]`。
- T3 A2：查重超时（无码）→ 退避重试仍失败 → 降级建单成功，`result["dedup_skipped"] is True`；补查重任务被调度（桩 delay=0 直接跑，验证 close/link 未误触发）。
- T4：降级后补查重命中另一同名单 → `close_issue` 被调 + 回链评论包含原单号。
- T5 A2：上游 5xx → 同 T3 降级路径。
- T6：401 bot → 401 `TOKEN_REJECTED_UPSTREAM`，消息无上游原文（回归 + 防泄露）。
- T7 A4：同标题已存在 → 409「任务已存在（Issue #N）」（回归）。
- T8：`create_standard_task` 403 → `code=403` 且不再出现「Bot Token 可能失效」；401 → `code=401` Bot Token 文案；超时 → 降级 `dedup_skipped=True`。
- T9：指标 install/observe/归一标签。
- T10：`_dedup_upstream_status` 双形态提取单测。
- T11：修 `test_issues_api.py` GitHub bot 401 用例为现行 401 契约。
