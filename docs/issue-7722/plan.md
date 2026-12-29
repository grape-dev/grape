# Issue #7722 实现方案

1. `sha_snapshot` 新增 `empty_repo` 字段与 `empty_repo_snapshot_fields`，解析命中时
   `resolved_snapshot_fields` 显式清除 `empty_repo`，首次 push 后自动恢复。
2. `VcsApiClient.is_empty_repo` 与 `repogit.repo_remote_is_empty` 探测远端是否无引用；
   `resolve_branch_tip_sha` 目标分支缺失时区分空仓（`empty_repo`）与非空仓缺分支
   （`target_branch_not_found`）。
3. `resolve_target_base_sha`、`resolve_dispatch_baseline` 对空仓返回 `empty_repo` 状态，
   `target_base_sha_unresolved=False`；派发闸门/交接守卫识别并放行。
4. `apply_a2a_sha_authority` 与 `_inject_baseline_resolution_env` 将状态写入卡片 payload
   与 `GRAPE_TARGET_BASE_EMPTY_REPO` env；解析命中后清空标记。
5. 预检/工作区基线闸门、push 快照校验识别空仓口径跳过默认分支比较；prompt 说明首次
   push 前跳过 `origin/<default>...HEAD`、push 后自动恢复。
6. 新增 `tests/runtime/test_issue_7722_empty_repo_dispatch.py` 覆盖空仓与首次 push 前后。
