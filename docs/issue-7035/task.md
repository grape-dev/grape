# Task — Issue #7035

1. [x] `skill_dir_guard.resolve_skill_dir`：工作树判定、`ls-files`/`check-ignore` 探测、改道 + `info/exclude` 登记。
2. [x] `skill_dir_guard.verify_materialized_dir`：物化后 `git status --porcelain` 自检，仅清理本次写入清单内未跟踪产物、其余未跟踪条目记 dirty 保留、保留已跟踪改动并记 WARNING；未检查/异常返回 `clean=False, checked=False, skipped=原因`。
3. [x] `SkillMaterializer._skill_target_dir` 接裁决并缓存，`materialize` 成功后自检。
4. [x] `CloudSandboxSink.git_probe`：暴露沙箱内 git 探测供 `SkillMaterializer` 共用裁决；`skill_dir` 保持纯读取不触发 `run_cmd`。
5. [x] 本机 worker（`engine/agent.py`）与直连（`pipeline/event_pipeline.py`）物化入口接同一裁决。
6. [x] `worktree_guard.WORKSPACE_EXCLUDE_PATTERNS` 白名单口径收敛到 `dev-workflow`/`org`/`qa`；复用既有 `.gitignore` 白名单，本 PR 不修改 `.gitignore`。
7. [x] 测试：受跟踪 / 未跟踪 / 已忽略 / 工作树外四种目标、自检分支、探测失败降级、exclude 后 rebase 端到端。

## 验证命令

```bash
python -m pytest tests/runtime/agents/test_issue_7035_skill_dir_guard.py
python -m pytest tests/runtime/test_issue_5452_asset_decoupling.py tests/runtime/test_issue_6036_snapshot_commit_guard.py
make lint
```

已知基线红（与本次改动无关）：`scripts/check_async_blocking.py` 计数 279/278（scheduler.py 历史漂移），
`tests/runtime/test_issue_2514_workspace_binding.py::TestTerminalCleanup::test_terminal_cleanup_archives_dirty_then_rebuild_clean`、
`tests/runtime/test_issue887_skill_consistency.py` 三条 enqueue 用例——均在 base SHA 复现。
