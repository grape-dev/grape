# Task: Issue #7514

> This doc contains no real IP, domain, password, account or token.

- [x] T1 `src/domains/mgmt/routes/plugins.py`：usage_map 段锁内仅 `SELECT nodes_json` +
      `fetchall`，`json.loads` 与按插件名累加移到锁外；容错/降级 warn 语义保持。
- [x] T2 审视同函数 `:501` 列表查询与 liked_by_me 锁段：锁段数量、锁序、锁内容均不变。
- [x] T3 测试 `tests/mgmt/test_issue_7514_plugins_usage_lock.py`：锁边界（`json.loads`
      调用时持锁深度为 0，改造前为 1 先红）、usage_count 口径、坏 JSON/空串/NULL 容错、
      场景变更后即时刷新。
- [x] T4 回归：插件列表/搜索/点赞/scope 用例、`tests/mgmt` 全量、ruff/py_compile。
- [x] T5 持锁实测：150 / 1000 场景数据集下包装 db_lock 记录单次持有秒数。
- [x] T6 文档：`docs/issue-7514/{spec,plan,task}.md`。