# Task 拆解：Issue #5407

| # | 任务 | 产出 | 状态 |
|---|------|------|------|
| 1 | 新增 `src/kernel/repo_rename.py` 仓库 id 主键映射缓存 | 模块 + 单元覆盖 | 完成 |
| 2 | `src/kernel/upstream_http.py` 跟随一次 + 重放同一请求 | 策略处理器 + `strip_credentials` | 完成 |
| 3 | `repo_manager._github_req_with_headers` 307/308 重放 + 落点解析 | 规范化名回写缓存 + 可操作错误 | 完成 |
| 4 | `executor` REPO_* 规范名派生与回写 | 注入前改写 | 完成 |
| 5 | 改名 webhook 主动刷新 | 缓存 + 托管登记迁移 | 完成 |
| 6 | 测试：T1–T11 覆盖 AC 与回归 | `tests/runtime/test_issue_5407_repo_rename_redirect.py` | 完成 |
| 7 | 验证：目标测试 + `make lint` + `scripts/check-arch.py` | 全绿 | 完成 |
| 8 | 五轴自审查 → 修复 → 建 PR → Issue 评论 → A2A QA | PR + 评论 | 完成 |
| 9 | 复审 F1：回帖策略用例打桩点改为 `open_with_policy` 单一出口 + 出口守卫 | `tests/api/test_result_post_policy.py` 全绿 | 完成 |
| 10 | 复审 F2/F3：303 写请求不重放 + 308/PATCH 用例 | 上游跟随语义符合 RFC | 完成 |
| 11 | 复审 F4：改名 webhook 先迁移登记、成功后写缓存 | 消除新名/旧登记并存窗口 | 完成 |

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