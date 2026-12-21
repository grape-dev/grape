# Spec: Issue #6944 — PR 场景误把无关最大 Issue 号注入 ISSUE_NUMBER

## 目标

收紧 PR→Issue 归属解析：只承认可确证信号，移除 `resolve_pr_issue_id` 的「issues 列表取编号最大」猜测式回退。无法确证关联时返回空串，走 `#5468` 的显式置空兜底，避免下游按错误 `ISSUE_NUMBER` 回帖/置审核点。

## 背景

PR #3851 无关联 Issue，但 `resolve_pr_issue_id` 从 payload 的 `issues` 列表取最大编号，把另一批 PR 的需求单 3722 注入为 `ISSUE_NUMBER`。该列表混有正文背景引用，不构成关联证据。

## 关联证据口径

- 采用：分支 `issue-N`、PR 标题 `#N`（跳过 PR 自引用）、正文/commit 声明式引用（`fixes/closes/关联 #N`，唯一命中）、平台关联端点 `pr_linked_issues` 唯一命中。
- 不采用：payload / PR 详情 `issues` 列表（背景引用）；平台关联端点出现多个无法区分的候选。
- 无关联：`ISSUE_NUMBER=""`、`ISSUE_NUMBER_MISSING=1`、`ISSUE_LINKED=0`。

## 验收

1. 无分支/标题强信号且 payload `issues` 仅含背景引用时解析为空串，会话 `ISSUE_NUMBER` 为空且 `ISSUE_NUMBER_MISSING=1`。
2. 仓库内存在更大编号 Issue 的同形复现不再解析出该无关编号。
3. 分支/标题强信号与 #680/#252 既有口径一致。
4. 平台关联端点 ≥2 候选判无关联并输出含候选的 WARNING；恰好 1 个正常命中。
5. 现有测试通过，新增用例覆盖无信号/单关联/多关联/仅背景引用/强信号回归。