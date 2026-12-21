# Plan: Issue #6702

## 改动清单

| # | 文件 | 改动 |
|---|------|------|
| 1 | `src/domains/mgmt/knowledge.py` | 哨兵常量 `OBS_KEY_NOT_FOUND`；缺失分支持久化 UPDATE + 首次 WARNING（写库失败 ERROR）；扫描/remaining SQL 排除哨兵；移除 `_sync_not_found`；`_query_knowledge_obs`/`read_entry_content` 过滤哨兵 |
| 2 | `src/domains/mgmt/public/__init__.py` | `list_baseline_knowledge_files`、`list_knowledge_obs_keys`、`knowledge_baseline_files` 本地 SQL 排除哨兵 |
| 3 | `src/domains/mgmt/routes/knowledge.py` | 看板列表/详情 obs_key 哨兵归空展示 |
| 4 | `scripts/fix_6702_dead_knowledge_links.py` | 存量回填：dry-run 默认、`--apply`、逐行 stat、可重入 |
| 5 | `tests/mgmt/test_6702_knowledge_dead_link.py` | 缺失→标记→排除→remaining 归零；第二轮不重放；哨兵读路径回退 |
| 6 | `docs/clusterDesignDocument/knowledge-obs-design.md` | 更新「模块级 set」已知未修说明为哨兵终态 |

## 测试 seam

公开行为：`_knowledge_sync_pass(storage)` 对死链行的可观测结果（DB obs_key 状态、日志一次性、remaining 计数），以及哨兵 obs_key 在 `_query_knowledge_obs`/`read_entry_content` 的回退语义。FakeStorage + 临时 workspace 文件 + 测试库行。

## 提交拆分（TDD）

1. `test(#6702)`: 先写失败测试（缺失行标记/排除/不重放断言）；
2. `feat(#6702)`: 哨兵实现 + 读路径过滤 + 脚本 + 文档。
