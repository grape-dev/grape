# Issue #8232 — 方案设计

## 根因

`src/domains/runtime/engine/branch_guard.py` 中 `read_workspace_head_ref()` 仅读取 `pr_head_ref`，不感知对应 PR 的生命周期；`check_pushed_head_ref()` / `check_receive_pack_refs()` 对任何 `pushed != head_ref` 无条件返回 `head_ref_mismatch`。PR 合并/关闭后标记不清理，与 `check_push_allowed()` 自身「从基线新建分支开新 PR」的指引矛盾。

## 设计

两侧结合（终态清理 + 守卫侧兜底）：

1. 新增 `_marker_pr_terminal_verdict(head_ref, repo_key, token, terminal_cache)`：通过既有 `fetch_pr_state(repo_key, head_ref, token=token)` 查询标记 head 分支的 PR 状态——
   - 无 PR 关联 → `no_open_pr` 放行；
   - `merged`/`closed` → 返回 `pr_terminal` 放行及 `marker_pr_head_cleanup` 清理指令（不在查询函数内写盘）；
   - `open` → 维持既有 `head_ref_mismatch` 阻断；
   - 查询异常 → fail-closed 阻断（`pr_state_unavailable`）；
   - 多 ref 场景通过 `terminal_cache` 按 `head_ref` 复用一次查询结果。
2. 新增 `_clear_marker_pr_head(repo_dir, head_branch, repo_key)` / `apply_marker_pr_head_cleanup(verdict, repo_dir, repo_key)`：复用 repogit 的 `_read_workspace_marker`、`PR_HEAD_MARKER_KEYS` 与 `_repo_lock`（按 `repo_base_dir(repo_key)` 对齐写入锁键），临时文件 + `os.replace` 原子替换，仅当标记 `pr_head_ref == head_branch` 时移除 `pr_head_*` 字段。
3. `check_pushed_head_ref` / `check_receive_pack_refs` 增加 `repo_key`/`token`/`terminal_cache` 可选参数，保持只读语义，仅在 mismatch 路径上做终态判定（匹配路径零额外查询）；未传 `repo_key` 的旧调用维持原语义。
4. `check_push_allowed()` 的 `pr_merged`/`pr_closed` 分支返回清理指令而不直接写盘；真实推送路径（`_hook_main`、`git_proxy._receive_pack_head_ref_check`、`repogit._repush_guarded_push` 非 dry-run 分支）调用 `apply_marker_pr_head_cleanup`，dry-run 预演不清理。
5. `src/api/git_proxy.py` 的 `_receive_pack_head_ref_check` 接收调用方传入的上游 VCS token（`_repo_token`），缺省回退 `workflow_probe_token(repo_key)` / `get_gitcode_token(repo_key)`，使服务端 PR 终态判定经 `VcsApiClient` 认证通道完成。

## 兼容性

- 签名向后兼容（新增可选参数，位置参数不变）。
- open PR 阻断、marker 缺失/不可读 fail-closed 行为保持不变。
