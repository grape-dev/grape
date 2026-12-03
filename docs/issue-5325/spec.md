# Spec: Issue #5325 — local-* 本机工作区基线哨兵参与 SHA 校验

> 来源：Issue #5325（Spec 评论 206277916 / 排期评论 206282186）｜目标分支：weekly-mys

## Objective
修复工作区基线校验把 `local-*` 本机工作区哨兵当作 `expected_baseline` 做 SHA /
ahead-behind 比对的问题；派发阶段把哨兵归一为目标分支真实 ref；同因连续失败改为
持久化熔断，避免 `#4373` 的「失败 → 重派 → 再失败」循环。

## Scope
### In Scope
- 校验器识别 `local-*` 哨兵并豁免 SHA / 引用比对（仅校验工作区归属与设备一致性）。
- 派发 / 承接写入前把 `local-*` 归一为真实目标分支；读取侧兼容历史脏值。
- 按 (repo, issue, error_type) 从持久化失败记录统计窗口内次数，超阈值停派。

### Out of Scope
- `#5001`（基线分叉自愈未进生产）、`#5275`（worktree checkout ref 当 pathspec）。

## Acceptance Criteria
- [ ] `expected_baseline=local-*` 时校验器不做 SHA 比对、不抛 `WorkspaceBaselineError`。
- [ ] 进程重启 / 换设备后同因失败仍累计并熔断。
- [ ] `local-*` 不再出现在 `expected_baseline` 与工作区归属标记中。
- [ ] `tests/runtime` 相关基线用例全绿；`#4373` 重派不再因 baseline mismatch 被 ProcessKilled。