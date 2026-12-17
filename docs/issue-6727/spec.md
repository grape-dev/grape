# Spec — Issue #6727 错误族修复 PR 滞留巡检（只读）

来源：Issue #6727 Spec（评论 209679599）。本文件只记录与实现直接相关的口径。

## 目标

一条只读巡检把「错误族 Issue → 修复 PR → 晋升 PR(dev-*→dev)」三跳关联成一张可执行
告警表；建单前先做复发判定（命中回填存量单，不新建）。

## 数据源与边界

- PR 数据 = `events` 表 PR 生命周期事件（opened/updated/merged/closed）payload，
  取数走 runtime public 任意拓扑原语（`pr_lifecycle_rows_any`），insight 侧不留 SQL。
- 阻塞码字段取 payload（顶层或 pull_request/merge_request 嵌套对象）：
  `approval_reviewers`（空 = reviewers=0）、
  `mergeable_state.approval_reviewers_required_passed`、`mergeable`（false = 冲突）。
  缺字段按 unknown 处理，不判为阻塞（Spec 风险缓解条款）。
- 巡检全程只读：不写 events / obs_alert_events / 不 merge / 不 assign / 不改标签。

## 输出

表列固定顺序：`issue / pr / base / head / age / blocking_codes / parent_pr / needs_action_by`。
排序稳定（age 倒序、父 PR 优先、再按 pr 号），同输入重复运行结果一致。

- 父 PR 归并：子 PR 的 base 指向某分支 X，且存在在途 PR 的 head == X → 该 PR 为父
  （出口/晋升 PR），子 PR 标注 `parent_pr=<父 PR 号>`；仅父 PR 一条升级告警。
  无此关系 → 回退逐 PR 告警（未命中不强行归并）。
- 晋升 PR：head 被其它在途 PR 当作 base 的在途 PR 单独成项（promotions 区），
  超阈值即告警（阈值 `GRAPE_PR_PROMOTION_AGE_HOURS`，默认 24h；
  巡检年龄阈值 `GRAPE_PR_FAMILY_AGE_HOURS`，默认 24h）。
- 阻塞码：`reviewers_not_assigned` / `approval_reviewers_required_passed` /
  `conflict_passed` / `age_over_threshold`。
- `needs_action_by`：含 `conflict_passed` → author（修冲突）；其余 → maintainer。
- 复发判定：`recurrence_check(repo, issue)` 复用在途 PR 查询——该 issue 名下仍有
  未合入在途 PR 时返回 `{create_new: false, existing_issue, in_flight_prs}`。

## 入口

- `GET /api/obs/pr-family`（人工/巡检表）
- `GET /api/obs/pr-family/recurrence?repo=&issue=`（建单前判定，autopilot 可调）
- 可见范围后端强制（visible_repo_keys；越权 repo → 404），与其余 /api/obs/* 一致。

## Acceptance

见 Issue #6727 Spec Acceptance Criteria（命中 #3451/#3157/#3450/#3612/#3621；
#3451 单独报出；四个子 PR 标注阻塞于父；复发命中新增 Issue 数=0；幂等；无写副作用；
现有测试通过 + 新增覆盖）。
