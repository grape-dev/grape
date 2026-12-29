# Issue #8232 — Spec

## 目标

修复 PR 进入 `merged`/`closed` 终态后，工作区标记 `.grape-workspace.json` 的 `pr_head_ref` 未清理导致的 `head_ref_mismatch` 误阻断：开发者按守卫指引从基线新建分支推送时被阻断，被迫 `--no-verify` 绕过。

## 需求要点

1. `check_pushed_head_ref()` / `check_receive_pack_refs()` 仅当标记对应仍 `open` 的在途 PR 时才启用 head_ref 校验；终态/无 PR 关联时放行新分支。校验函数保持只读，终态时返回需清理的标记指令（`marker_pr_head_cleanup`），由真实推送路径执行清理。
2. `check_push_allowed()` 的 `pr_merged`/`pr_closed` 分支同样只返回清理指令；hook、git-proxy、repush 真实推送路径（非 dry-run）应用清理，dry-run 预演不产生副作用。
3. 标记删除与 repogit 写入共用 `_repo_lock` 临界区并采用临时文件原子替换，避免并发 read-modify-write 丢失 `workspace_identity`/`branch_delivered` 字段；`pr_head_*` 键清单由 repogit 单一常量维护。
4. 多分支推送按 `head_ref` 缓存终态判定结果，循环内不重复查询 PR。
5. git-proxy 服务端路径传递/派生可用 VCS token（上游 `_repo_token`，缺省回退 `workflow_probe_token`/`get_gitcode_token`），使 PR 终态查询走 `VcsApiClient` 认证通道而非 worker 子进程。
6. 标记缺失 / 不可读 / PR 状态查询失败时维持 fail-closed。
7. 不削弱 open PR 的既有约束；不改动 `--no-verify` 逃生通道。

## 验收标准

- PR 合并（merged）/关闭（closed）后从基线新建分支推送不再触发 `head_ref_mismatch`。
- open PR 下推送非 head 分支仍被 `head_ref_mismatch` 阻断。
- 终态判定后由真实推送路径清理标记中的 `pr_head_*` 字段，且不丢失其它工作区字段。
- 回归测试覆盖 merged / closed 终态、dry-run 无副作用、多 ref 单次查询与 git-proxy 认证通道；相关套件已登记 CI 门禁。
