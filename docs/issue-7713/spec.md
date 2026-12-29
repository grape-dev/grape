# Issue #7713 Spec: 上游 VCS 仓库不可达的一致性预检与可诊断失败归类

## Goal
上游 VCS 仓库不可达（403 Project not found / VCS_ISSUE_MISSING / 权限撤销）时，平台提供统一错误归类、轻量可达性预检、明确终态与补丁降级交付通道。

## Acceptance
- 派发前上游不可达时任务标记不可执行并给出 `upstream_repo_unavailable` 原因码。
- 403 Project not found 与 VCS_ISSUE_MISSING 统一归类为上游仓库不可用，输出 repo_key / HTTP 状态 / VCS 错误码 / 台账-VCS 不一致标志。
- 不可恢复错误有明确终态与通知，本地改动可通过补丁降级通道收敛。
- 回归用例覆盖任务中途上游删除/权限撤销。
