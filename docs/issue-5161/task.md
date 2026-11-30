# Task: Issue #5161

- [x] 定位回炉/claim/派发缺口语义与 AGENTS.md 写入方
- [x] 在 `_requeue_no_progress` 回炉成功后增加工作区/技能预检
- [x] 就绪即跳过，工作区缺失时复用既有建树入口
- [x] 技能缺失时复用 direct 物化入口
- [x] 失败显式告警 + 结构化诊断
- [x] 目录存在性断言（cwd / worktree gitdir / AGENTS.md / .skills）
- [x] 回归用例（重建/跳过/失败/延期/回炉触发）
- [x] `tests/runtime/test_repogit.py`、`test_issue_3482_workspace_order.py`、
      `test_issue_2245_git_writable.py`、`test_issue_2793_no_progress.py` 回归通过
- [x] `scripts/check-arch.py` 通过；F821/F811/db_lock 门禁通过
      （`make lint` 的 duplicate-defs 命中为基线既有 `sandbox/ledger.py`，非本单改动）