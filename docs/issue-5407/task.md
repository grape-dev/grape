# Task 拆解：Issue #5407

| # | 任务 | 产出 | 状态 |
|---|------|------|------|
| 1 | 新增 `src/kernel/repo_rename.py` 仓库 id 主键映射缓存 | 模块 + 单元覆盖 | 待办 |
| 2 | `src/kernel/upstream_http.py` 跟随一次 + 重放同一请求 | 策略处理器 + `strip_credentials` | 待办 |
| 3 | `repo_manager._github_req_with_headers` 307/308 重放 + 落点解析 | 规范化名回写缓存 + 可操作错误 | 待办 |
| 4 | `executor` REPO_* 规范名派生与回写 | 注入前改写 | 待办 |
| 5 | 改名 webhook 主动刷新 | 缓存 + 托管登记迁移 | 待办 |
| 6 | 测试：T1–T11 覆盖 AC 与回归 | `tests/runtime/test_issue_5407_repo_rename_redirect.py` | 待办 |
| 7 | 验证：目标测试 + `make lint` + `scripts/check-arch.py` | 全绿 | 待办 |
| 8 | 五轴自审查 → 修复 → 建 PR → Issue 评论 → A2A QA | PR + 评论 | 待办 |

## 验证命令

```bash
python3 -m pytest tests/runtime/test_issue_5407_repo_rename_redirect.py -q
python3 -m pytest tests/kernel/test_upstream_policy_cache_ttl.py \
  tests/runtime/test_issue_3580_upstream_tls.py \
  tests/runtime/test_issue_5165_timeout_policy.py -q
python3 -m pytest tests/runtime/test_repogit.py \
  tests/runtime/test_issue_3482_workspace_order.py \
  tests/runtime/test_issue_2245_git_writable.py -q
make lint
python3 scripts/check-arch.py
```