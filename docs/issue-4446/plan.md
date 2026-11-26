# Plan: Issue #4446 实现方案

## 改动清单

1. `src/domains/runtime/vcs/release_guard.py`
   - 新增因由常量 `REASON_TARGET/ANCHOR/TITLE/RELATED` 与 `REASON_HINTS` / `reason_hint()`：
     409 detail 的 `reason`/`hint` 单一来源。
   - **新增授权闸 `authorize_cross_issue(task_issue, target_issue, scope_ok, issue_exists)`**：
     跨单写入的三重条件（本仓会话 scope → 目标单在本仓存在 → 探测本身成功）在此收敛，
     探测失败 fail-closed；通过后落审计并返回 (True, "", "")。目标即任务单时直接放行
     （「回填本单正文、正文里引用了别的单」不触发探测、不落审计）。
   - `check_issue_consistency(..., with_reason=False)`：默认仍返回两元组（#2225 既有调用方
     与用例零改动）；`with_reason=True` 时第三元返回因由。`allow_cross_issue=True` 保持
     「本请求不校验」的原语语义——授权由上面的闸负责，避免把授权逻辑埋进纯函数。
   - 新增 `_audit_cross_issue()` + `_audit_db_target()`：审计写 runtime 域库（有自有 DSN 走
     `db_registry`，否则回落进程库 `t_runtime(...)`，沿用 #3811 口径）；INFO 允许行先打，
     DB 写失败只降级 WARNING。

2. `src/api/git_repo_api.py`
   - 5 个请求模型加 `allow_cross_issue`（4 个 spec 字段 + `IssueCreateBody`，令 7 个调用点
     全部可透传），共用 `_ALLOW_CROSS_ISSUE_DESC` 契约文案。
   - `_release_guard_reject` 增 `owner/repo/provider`；开关为真时先过 `authorize_cross_issue`
     （`_release_guard_scope_ok` 比对会话 `repo_key`，`_release_guard_issue_exists` 发一次
     GET：404 → 不存在，其它异常 → 上行 fail-closed）。
   - 409 detail 增 `reason`/`hint`；失败时 `observe_blocked(reason)` 记
     `grape_release_guard_blocked_total{branch}`（指标异常不得改变 409 契约）。
   - 7 个调用点全部透传开关。

3. `src/kernel/release_guard_metrics.py`（新增）
   - 照 `comment_metrics.py` 的 install/observe 双通道：`install(registry)` 按 registry
     幂等，未安装时 observe 为 no-op（kernel 不依赖 domains）。
   - `BRANCHES = ("target","anchor","title","related")`，未知归 `other`（标签基数有界）。
   - 进程内 15min 滑动窗口 + `GRAPE_RELEASE_GUARD_ALERT_THRESHOLD`（默认 20，窗口内 > 阈值）
     → 打 ERROR `RELEASE_GUARD_ALERT`（worker 不暴露 /metrics，Loki 通道兜底）。

4. `src/domains/insight/observability/__init__.py`
   - `_install_release_guard_metrics(registry)`，与 comment/org/db-lock 指标同批注册。

5. `src/domains/runtime/migrations/release_guard_audit_table.py`（新增）+
   `src/api/db_setup.py` 注册 `202611260005`（base 已占 001/002，#4445 改号占 003，#3819 占 004）
   - 幂等建表 + 3 个索引 + post_check（表与索引都在位才盖章）；`domains=("runtime",)`。

6. `configs/table_ownership.json`
   - `grape_t_release_guard_cross_issue_audit` → `runtime`（归属唯一权威清单，三库拓扑下
     非 runtime 进程跳过建表）。

7. `contracts/openapi_baseline.json`
   - **无需改动**：本次只加请求体字段，未增删 endpoint，`endpoint_count`/`groups` 不变；
     `tests/contracts/` 与 `tests/api/test_openapi.py` 对 git-repo 组的契约断言照旧通过。

8. `tests/runtime/test_issue_4446_release_guard_cross_issue.py`（新增 18 例）、
   `tests/kernel/test_issue_4446_release_guard_metrics.py`（新增 12 例）。

## 回归与风险

| 风险 | 影响 | 处置 |
|---|---|---|
| 开关被滥用，跨单串稿重新可行 | 高 | 三重条件 + fail-closed + 审计落库；scope 判据用会话 `repo_key` 而非请求字面量 |
| `check_issue_consistency` 改签名打断既有调用方 | 中 | 默认两元组返回，`with_reason=True` 才三元组；#2225/#4257/#3811 用例不改一字全绿 |
| 审计表不可写阻断写入 | 中 | INFO 行先打、DB 写失败仅 WARNING，不影响已获准写入 |
| 指标标签基数膨胀 | 低 | branch 限四枚举，未知归 `other` |
| pulls create 无「目标单」维度，开关等于本请求不校验 | 低 | 与 spec 口径一致（该分支只做 title/related 校验），已在用例中锁定 |

## 验证

```
pytest tests/runtime/test_issue_4446_release_guard_cross_issue.py \
       tests/kernel/test_issue_4446_release_guard_metrics.py \
       tests/runtime/test_issue_2225_release_guard.py \
       tests/runtime/test_issue_4257_release_guard_link_chain.py \
       tests/runtime/test_issue_3811_release_guard_domain_routing.py   → 75 passed
pytest tests/api/test_table_ownership.py tests/api/test_migration_track_guard.py \
       tests/kernel/test_check_destructive_ddl.py                      → 50 passed
```

基线上已存在的 5 个红用例（`test_contract_required_operations_2081`、
`test_foreign_table_refs`、`test_silent_except_ratchet` ×2、`test_openapi` ops 集合漂移）
经 stash 对照确认与本改动无关，未纳入本次修复范围。