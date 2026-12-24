# Slow Endpoints Governance: Issue #7864

> 基线口径：faro.tracing.fetch，2026-12-23 09:23 ~ 2026-12-24 09:23 CST，累计 803,854s / 161,036 次。
> 完整 54 行原始导出未随 Issue 载荷提供；下表覆盖 Issue 评论列出的全部 P0/P1 具名接口，P2 按同族根因归类，拿到原始导出后可按同一模板逐行映射。

## P0 / P1 具名接口根因与处置

| 接口 | 基线 | 根因 | 处置 | 本单状态 |
|---|---|---|---|---|
| `/api/issues/{owner}/{repo}` | 652,207s / 54,050 / p50 1.4s / p95 28.2s | 串行 SQL ~10+；events 聚合拉 result/summary 大列且持锁；PR 伪卡片整仓扫描；per_page=0 与多仓 IN 长尾 | 由 #7868 专项治理列表主链；本单不重复实现，对齐契约与复测 | 姊妹单承载 |
| `/api/takeover/sessions` | 58,643s / 2,555 / p95 4.9s | 列表每行再查 2 次边界/skipped 事件（2N 次），全程持 db_lock | `skipped_dispatch_counts()` 两次批量查询替代 2N；读查询走 `read_cursor_for("runtime")` | 已修复 |
| `/api/issues/mine` | 50,023s / 56,149 / p50 415ms / p95 3.0s | 与 `/api/issues` 共用 `_query_tasks` 富化链，串行往返同源 | 由 #7868 复用主链优化；本单不重复改动 | 姊妹单承载 |
| `/api/scenes/with-pipeline` | 15,987s / 21,451 / p95 2.8s | 每请求 2~3 次作用域 COUNT；跨场景重复技能 scope 判定；skill_id 显示名逐节点重复查询 | 单 SQL 返回 total + 配对计数；跨场景共享 scope 缓存；请求级 id 显示名缓存 | 已修复 |
| `/api/pipeline/{owner}/{repo}` | 4,977s / 3,219 / p95 5.2s | 窗口×3、事件、issue 批量、无事件任务、执行态、留痕解析全部在 db_lock 内串行 | 统一走 `read_cursor_for("runtime")` 只读免锁通道，留痕解析接 reader | 已修复 |
| `/api/scenes/branches/{owner}/{repo}` | 3,671s / 925 / p95 23.7s | 最多 20 页 GitCode 分支串行翻页，单次 300~800ms；90s 缓存未命中即长尾 | 前两页顺序探测，后续页滚动窗口并发（env `BRANCHES_FETCH_WORKERS` 可配，默认 1）；按页序检查，短页/错误即停并截断后续批次 | 已修复（并发度待实测收敛） |
| `/api/issues/{issue_id}/pipeline` | 3,343s / 2,003 / p95 4.2s | issue 回读与留痕解析持 db_lock；分段加载串行 | issue 回读走 `runtime_read`；留痕解析传 reader 出锁 | 已修复 |
| `/api/events/detail/{id}` | 3,243s / 3,926 / p95 3.0s | `get_agent_logs()` 在事件详情读路径持 db_lock；详情仍为多段只读查询 | `get_agent_logs(reader=...)` 走 `runtime_read`；后续可合并详情多段查询 | 已修复（核心锁点） |
| `/api/runtime/tasks/{task_id}/status` | 轮询接口（在范围内） | 轮询调用通用 `get_task()`：全列 + join runtimes + 每次解密 `env_extra` | 新增窄列 `get_task_status_view()`：8 列、不解密、不 join | 已修复 |

## P2 其余接口分类（按同族根因）

| 根因族 | 典型特征 | 处置方向 |
|---|---|---|
| A. runtime 读路径持锁 | 路由层 SELECT 直接 `with db_lock` | 改用 `runtime_read` / `read_cursor_for("runtime")`，对应测试补不持锁断言 |
| B. 串行 SQL / N+1 | 一请求多次串行批量查询或循环内查询 | 批量化/单 SQL/请求级缓存；以分段耗时定位 |
| C. events 大列全量聚合 | 拉 result/summary 后在 Python 分组 | 窄列 + 覆盖索引 + SQL 聚合；#7868 已覆盖列表主链 |
| D. 外部 VCS 串行翻页 | 分支/仓库/评论翻页 | 并发拉页 + TTL 缓存 + 写路径失效 |
| E. 场景配置/展示名重复解析 | 跨场景重复 scope 判定、skill 显示名解析 | 单次批量映射 + 请求级缓存（本单已落 with-pipeline 路径） |
| F. 响应/队列阻塞 | 状态轮询携带大列或解密、动态枚举全量 | 窄列状态投影；全量口加护栏/分页 |

## 上线复测口径

1. 同一 faro 数据源与路由模板聚合规则，取优化上线后连续 24h。
2. 对比指标：调用次数、p50、p95、>3s 占比、累计等待秒；核心接口 p95 ≤ 1s。
3. 受限项给出阶段目标：分支列表受外部 GitCode 单次 300~800ms 制约，并发收益 `<undecided: 需要 GitCode 分支接口限流阈值与 W=2/3/5 并发吞吐/p95/错误率实测>`（默认 `BRANCHES_FETCH_WORKERS=1` 保持串行，登记见 `pending-values.md`）；列表主链以 #7868 合并后结果为准。

## 本地验证记录

- 新增回归：`tests/runtime/test_issue_7864_slow_endpoint_governance.py` 与 `tests/mgmt/test_issue_7864_scene_governance.py`（takeover 批量计数与边界、agent logs 免锁读、task status 窄列不解密、pipeline 窗口默认代理免锁读、场景作用域计数单查询语义、分支滚动窗口并发页序、短页停止与错误停止且不再提交后续批次）。
- 分支分页滚动窗口并发单测覆盖页序、短页停止与错误停止语义；默认 W=1 保持串行，性能收益待并发度按 `pending-values.md` 实测收敛后记录。
- 既有回归：scene pagination + skill display 48 passed；pipeline trace/route guard 28 passed；issue pipeline detail 相关用例 passed；check-arch PASS。
