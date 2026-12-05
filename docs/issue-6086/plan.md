# Plan: Issue #6086

## 方案

### 1. 单一裁决模块 `src/domains/runtime/vcs/issue_sync_gap.py`

`resolve_issue_sync(repo_keys, issue_number, probe, persist)` 返回统一快照：

| status | 含义 |
|--------|------|
| `exists` | 平台台账有 + VCS 核验存在（vcs_check=ok） |
| `vcs_missing` | 平台台账有 + VCS 明确 404（vcs_check=missing） |
| `platform_missing` | 平台台账也无（普通 404，vcs_check=unavailable） |
| `unknown` | 无法核验（无 token/网络/熔断，fail-open） |

- 台账读取复用跨域只读口 `runtime_public.issue_brief`（本 PR 增补 `vcs_exists`/`vcs_checked_at`）。
- 未核验行现场调 `fetch_issue_via_vcs` 核验，并把结论回写 `issue.vcs_exists`/`vcs_checked_at`
  （复用 `apply_issue_vcs_existence_any`），避免重复打上游。
- `probe=False` 供高频路径只读台账结论。

### 2. `issues detail` 显式输出 VCS 状态

`_issue_sync_fields()` 在 detail 出口叠加 `vcs_check`/`vcs_exists`/`vcs_checked_at`；
命中 `vcs_missing` 时附 `vcs_check_reason` 与 `degraded_read_path`。VCS 兜底出口直接 `vcs_check=ok`。

### 3. git-repo 404 可机读语义 + 降级

- `git-repo issues get`：捕获上游 404，若平台台账有该 Issue → 保持 HTTP 404，detail 增补
  `error_code=VCS_ISSUE_MISSING`/`reason`/`vcs_missing`/`platform_issue`/`degradation`；
  台账也没有 → 原样透传。
- `comments create`：同上；`CommentBody.allow_platform_fallback=true` 时把评论写入平台
  `events`（`event_type=issue_comment`、`source=platform_fallback`、payload `degraded_from`），
  返回 200 + `degraded=true`/`storage=platform_event`/`platform_event_seq`。

## 影响面

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/vcs/issue_sync_gap.py` | 新增：裁决 + 降级 payload |
| `src/domains/runtime/public/__init__.py` | `issue_brief` 增补 VCS 两列（增量字段） |
| `src/domains/runtime/routes/issues.py` | detail 叠加 vcs_check |
| `src/api/git_repo_api.py` | get/comments 404 增强 + 降级评论 |
| `tests/runtime/test_issue_6086_issue_sync_gap.py` | 新增回归 |

## 风险

- 现场核验增加一次上游调用：仅对**未核验**台账行触发，回写后不再重复；失败 fail-open。
- 降级评论写事件流：仅显式开关触发，payload 标记 `degraded_from`，不触发流水线派发。