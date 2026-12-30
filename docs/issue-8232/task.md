# Issue #8232 — 任务拆解

1. `src/domains/runtime/engine/branch_guard.py`
   - [x] 新增 `_PR_HEAD_MARKER_KEYS`、`_clear_marker_pr_head()`（锁 + 原子替换）、`apply_marker_pr_head_cleanup()`、`_marker_pr_terminal_verdict()`
   - [x] `check_pushed_head_ref()` / `check_receive_pack_refs()` 保持只读语义，增加 `repo_key`/`token`/`terminal_cache`，mismatch 路径做 PR 终态判定并返回清理指令
   - [x] `check_push_allowed()` 的 `pr_merged`/`pr_closed` 分支返回清理指令，由真实推送路径落盘
   - [x] `_hook_main` 调用传入 `repo_key` 并在校验循环后复用缓存、执行终态清理
2. `src/domains/runtime/engine/repogit.py`
   - [x] 共享 `PR_HEAD_MARKER_KEYS` 常量；`_repush_guarded_push()` 在非 dry-run 分支应用终态清理并透传 token
3. `src/api/git_proxy.py`
   - [x] `_receive_pack_head_ref_check` 调用传入 `repo_key` 与上游 VCS token（回退 `workflow_probe_token`/`get_gitcode_token`），并执行终态清理
4. 测试
   - [x] 新增 `tests/runtime/test_issue_8232_head_ref_terminal_marker.py`（merged/closed 放行与延迟清理、check_* 只读、open 阻断、查询失败 fail-closed、无 PR 放行、legacy 无 repo_key 阻断、多 ref 单次查询、缓存复用、dry-run 不清理、hook/git-proxy 真实路径清理、git-proxy token 传递与回退、VcsApiClient 认证通道）
   - [x] 更新 `tests/runtime/test_issue_7475_head_ref_alignment.py`：hook / git_proxy 用例固定 PR 为 open，钉住 open-PR 阻断语义
5. CI 门禁
   - [x] `.github/workflows/lint.yml` 新增 pytest step 登记两套 head_ref 用例
   - [x] `.github/workflows/windows-smoke.yml` branch_guard 清单补充两套用例
6. 文档
   - [x] `docs/issue-8232/spec.md` / `plan.md` / `task.md` 同步只读校验、延迟清理、认证通道与缓存设计
