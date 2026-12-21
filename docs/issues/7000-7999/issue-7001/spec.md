# Spec: Issue #7001 — knowledge_sync_loop 死链行 ERROR 风暴收敛（#6702 复发升级）

完整 Spec 见 Issue #7001 评论 210565654（issue agent 发布），本仓存档为开发依据副本。

## Objective
消除 docs/incidents/* 死链行导致的约 507 条/小时 ERROR、obs_key 永空与扫描空转；
连续 2 个 pass ERROR=0、remaining 收敛、sync complete 可达、24h 无新增孤儿行。

## 范围与收敛约束
- 复用 #6702 spec（评论 209591027）方案 A：`obs_key='__not_found__'` 哨兵，不新增列。
- 实现载体 = PR #3677（feat/issue-6702，open/mergeable）：合并进 feat/issue-7001 后
  评估覆盖度，禁止另起一套重复实现。
- Out of scope：不新增列（路线 B）、不改 OBS 客户端、不 DELETE knowledge 行。

## PR #3677 覆盖度评估（本单增量仅两项）
| 验收项 | #3677 覆盖 | 本单增量 |
|---|---|---|
| 哨兵标记、扫描排除 | ✅ | — |
| 游标先推进（任何 continue 不跳过） | ✅ | — |
| 未物化仓库不置哨兵 | ✅ | — |
| 死链首轮单条 WARNING、写库失败才 ERROR | ✅ | — |
| 读取/看板/删除清单归空 | ✅ | — |
| 存量清洗脚本（dry-run/--apply/可重入） | ✅ | — |
| pass 末汇总含 dead_link 计数 | ❌ | 补 `dead_link` 计数 |
| 500 条全死链单 pass 回归 | ❌ | 新增 test_7001 回归用例 |

## Acceptance Criteria
同 Issue #7001 Spec（连续 2 pass ERROR=0 / remaining 收敛 / 500 全死链单 pass 退出 /
清洗清单留档 / 既有+新增测试全通过）。
