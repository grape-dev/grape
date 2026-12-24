# Plan — Issue #6727

## 改动

1. `src/domains/runtime/public/__init__.py`：新增 `pr_lifecycle_rows_any(repo_keys,
   limit)` —— events 表 PR 生命周期行（任意拓扑游标，seq 倒序取全局最新 limit 条；
   多块各自取 limit 后合并重排截断）。这是唯一 SQL 落点，insight 侧不直查 events
   （表归 runtime 域）。不设存在期时间下界：长期滞留 PR 的最后事件可能远早于近期事件。
2. `src/domains/insight/observability/pr_family.py`（新模块）：
   - payload 字段提取（base/head/mergeable/approval_reviewers/approval_reviewers_required_passed，
     顶层与 pull_request/merge_request/object_attributes 嵌套两处取）；
   - 在途 PR 状态机（最新事件 opened/updated → 在途；merged/closed → 终态），
     age 取窗口内最早事件；
   - parent/promotion 归并（head 被其它在途 PR 用作 base → 父 = 晋升 PR，单列 promotions）；
   - blocking_codes + needs_action_by 派生；固定列序 + 稳定排序；
   - `patrol(user, repo)`（只读，无任何写）与 `recurrence_check(user, repo, issue)`。
3. `src/domains/insight/observability/alerts.py`：新增 `pr_family_alert_rows(rows)`——
   阻塞告警分类与升级（父 PR 一条升级告警 + 晋升 PR 单列 + 无父回退逐 PR），
   纯函数、不落库，由 pr_family 巡检调用。
4. `src/domains/insight/routes/observability.py`：两个只读 GET 路由
   （/api/obs/pr-family、/api/obs/pr-family/recurrence），可见范围强制 + 越权 404。
5. `tests/insight/test_issue_6727_pr_family.py`：夹具覆盖父/子归并、晋升单列、
   阻塞码、复发命中、幂等重跑一致、无写副作用（events/obs_alert_events 行数不变）。

## 不改 loops.py / gap.py 的理由

- 巡检是按需只读（人工/autopilot 经路由调用），不是 30s 后台循环，挂进 loops 的
  beat/fail 健康记账没有对应循环体；
- 复发判定复用的是「在途 PR 查询」（与巡检同一原语），不是 gap 的静默探测口径。
  若后续把巡检升为定时循环，再接入 loops.beat。

## 测试 seam

- 公开 seam：`patrol()` 返回结构与 `GET /api/obs/pr-family` 路由（用户可见范围），
  用 TestClient + user_repos 行覆盖端到端；纯逻辑（归并/排序/阻塞码）经同一路径覆盖。

## 验证

- `python3 -m unittest discover -s tests/insight -p "test_*.py"`（新文件必须 Ran N>0）；
  再跑 `python3 -m unittest tests.insight.test_issue_6274_serial_pr_alert` 回归相邻模块。
