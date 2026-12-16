# Plan: Issue #7001

## 方案
以 PR #3677（feat/issue-6702）为实现载体：`git merge origin/feat/issue-6702` 进
feat/issue-7001，复用哨兵/游标/日志退避/清洗脚本全套实现；本单只做最小增量。

## 增量改动
1. `src/domains/mgmt/knowledge.py`：`_knowledge_sync_pass` 末汇总补 `dead_link`
   计数（哨兵置成功的行数），口径 `scanned/synced/failed/dead_link/remaining`。
2. `tests/mgmt/test_7001_knowledge_dead_link_regression.py`：
   - 500 条全死链单 pass 扫完退出：全部置哨兵、remaining=0、不重复重选
     （每行恰一次 WARNING、id 集合一致）、无 ERROR、汇总含 dead_link=500；
   - 第二个 pass 无重放（等价连续 2 pass ERROR=0）。

## 存量清洗与留档（执行口径，代码复用 #3677 脚本）
- dry-run 导出清单：`python3 scripts/fix_6702_dead_knowledge_links.py | tee 清单文件`
  （逐行 `id=... repo=... file=...`）；
- `--apply` 可重入、逐行 stat、仅本地已物化仓库行置哨兵、无 DELETE；
- 回滚：按清单 `UPDATE agent_shared_knowledge SET obs_key='' WHERE id IN (...)`
  （哨兵行回到扫描集，交给 sync 正常处理）。
- 上游 docs/incidents 写入口按 #6113 收口，清洗后观测 24h 无新增。

## 测试 seam
`kn._knowledge_sync_pass(storage)`（公开行为 = DB 行状态 + 日志），与 #6702
测试同一 seam，不新建。
