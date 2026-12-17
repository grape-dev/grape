# Spec: Issue #6702 — knowledge_sync_loop 死链行持久标记与收敛

## 目标

`knowledge_sync_loop` 对死链行（本地文件已不存在、`obs_key` 为空的 knowledge 行）的每轮重放与不可收敛状态：

- 停止每小时 ERROR 刷屏（重启/多实例重放）；
- 扫描集不再单调增长；
- `remaining` 归零可达，`[knowledge] sync complete, all data migrated to OBS` 信号可达成。

## 方案

`obs_key` 哨兵值 `OBS_KEY_NOT_FOUND = '__not_found__'`（`src/domains/mgmt/knowledge.py` 单一真源）承载死链终态，不改表结构：

1. `_knowledge_sync_pass` 文件不存在分支：仓库根在本机（本实例已物化该仓库）时，同事务内 `UPDATE agent_shared_knowledge SET obs_key='__not_found__', updated_at=now()`；写库失败记 ERROR，成功记首次 WARNING（含 id/路径）。仓库根不在本机只跳过——各实例 workspace 跟随运行用户家目录、互不共享，看不出文件是「远端已物化、本机没有」还是「已删除」，置哨兵会把它永久移出扫描集且无撤销路径。
2. 扫描/remaining SQL 只用一个谓词 `(obs_key='' OR obs_key IS NULL)`：哨兵既不等于空串也不为 NULL，天然不在扫描集与 remaining 计数内，不另加恒真的排除条件。每行处理前先推进扫描游标，任何 `continue`（未物化 / 置哨兵 / 写库失败）都不得让下一轮取回同一批行。
3. `_sync_not_found` 模块级内存集合移除——持久性由 DB 哨兵承担，重启/多实例不再重放。
4. 读取 `obs_key` 的各处显式过滤哨兵：`_query_knowledge_obs`、`read_entry_content`、`list_baseline_knowledge_files`、`list_knowledge_obs_keys`、`knowledge_obs_keys_scoped`（事件清理删除清单）、`knowledge_baseline_files` 本地 SQL、物化文件字典（`agent_knowledge_files` / `member_files_pi` 的 obs_key 归空，不生成无效 OBS URL）、知识看板列表/详情（obs_key 显示为空）。
5. 存量死链行一次性回填脚本 `scripts/fix_6702_dead_knowledge_links.py`：与 sync pass 共用 `knowledge_full_path` / `knowledge_repo_materialized`，逐行 stat 校验后置哨兵；未物化仓库的行不动。默认 dry-run，`--apply` 生效，可重入。

## 边界

- 不改 OBS 客户端/凭据/bucket 结构；不重迁 `obs_key` 已非空行；不重构 sync 调度框架。
- incidents/evidence 死链行（Loki 33 条/1h）经查为仓外 alert-dispatcher 直插 DB 产生（scope 填 repo_key、obs_key 空、文件只存在于远端 `docs/incidents-sync-*` 分支，见 Issue #6113 分支脚本考据）；仓内写路径（write_knowledge/member 上传/baseline upsert）均已落库即归档 OBS。本 Issue 以哨兵标记收敛该类新行：每个死链行首个 pass 一次性标记（WARNING 一次）后移出扫描集，不再累积、不再重放；写入口 scope 白名单防线归 Issue #6113（PR #3079）。

## 验收

1. 文件缺失分支后该行 `obs_key='__not_found__'`，不再进入下一轮扫描集；
2. 重启 mgmt 后同批 id 不再产生 `sync skip` ERROR；
3. `COUNT(*) WHERE obs_key='' OR IS NULL` 不因死链行累积，收敛后可观测 sync complete；
4. 多实例下同一死链事件不重复刷日志（sync pass 已有 meta 单实例锁 + 哨兵幂等 UPDATE）；
5. 新增用例覆盖「缺失→标记→排除→remaining 归零」与「重启不重放」；
6. 新增 incidents/evidence 死链行不再停留扫描集（首个 pass 标记收敛）；
7. 用例覆盖「仓库未在本实例物化时不置哨兵」与「哨兵行的物化文件字典 obs_key 为空、不生成 OBS URL」。
