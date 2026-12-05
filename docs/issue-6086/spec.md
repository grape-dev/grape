# Spec: Issue #6086 — 平台 Issue 存在但 GitCode 侧缺失（同步缺口）

> Target Branch: `weekly-mys`

## 背景

平台 `issue` 台账里可能存在一张卡片（复现：`agent-best-practices/fix-system-agent#468`），
而代码托管平台（GitCode/GitHub/Gitee）仓库侧没有对应 Issue：
- `issues detail` / `issues list` 可读，但 `vcs_check=unavailable`（默认「未知/存在」）；
- `grape git-repo issues get --number 468` 与 `comments create` 返回 HTTP 404；
- `git-repo issues list(state=all)` 不含 #468。

调用方无法区分「Issue 真的不存在」与「平台/VCS 同步缺口」，Issue 链路不可读、不可回帖。

## 目标

1. 明细/列表对「平台台账有、VCS 侧无」显式输出 `vcs_check=missing`（区别于 `unavailable`）。
2. `git-repo issues get` / `comments create` 的 404 增加可机读标识（`error_code=VCS_ISSUE_MISSING`），
   与真正不存在的 404 区分。
3. 提供降级路径：平台侧读取（`issues detail` 的 events + pipeline）始终可用；VCS 缺号时评论可
   显式降级写入平台事件流（`allow_platform_fallback=true`），内容不丢。
4. 回归用例覆盖「平台有、VCS 无」识别、回写、404 语义与降级评论。

## 非目标

- 不改造上游 VCS 平台 Issue API。
- 不在 404 路径静默「补建」新 Issue：上游 Issue 编号由平台自增，重建会得到**新编号**，
  无法恢复原编号，且存在重复建单风险。补建交由显式运维/补建任务（本 PR 只提供可机读缺口
  标识与降级读写路径）。
- 不改动仓库级 `vcs_missing`（Issue #3759）语义，两者作用域不同（仓库 vs 单 Issue）。

## 验收标准

- [x] 平台台账存在、VCS 侧 404 的 Issue，`issues detail.vcs_check` 输出 `missing` + `vcs_check_reason=vcs_issue_missing`。
- [x] `git-repo issues get` / `comments create` 404 携带 `error_code=VCS_ISSUE_MISSING`、`vcs_missing=true`、`degradation` 指引。
- [x] 平台台账也没有时，404 保持原样（不误标同步缺口）。
- [x] `comments create` 显式 `allow_platform_fallback=true` 时评论落平台事件流，返回 `degraded=true`。
- [x] 现有测试通过，新增用例覆盖上述场景。