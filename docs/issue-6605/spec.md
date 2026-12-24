# Spec — Issue #6605 生产库 schema 漂移：plugin_state scope 列缺失 / RepoBotToken rc miss

> 承接 Spec（Issue 评论 #208992755，rating=ready）。本文为 coding 侧落地版，口径与原 Spec 一致。

## 目标

消除生产库 schema 漂移导致的插件状态与仓库 bot 凭据读取降级：

1. `plugin_state` 的 hidden/disabled 名单读取不再因 `grape_t_plugin_registry` 缺 `scope`/`owner_id` 列而恒 1054、恒降级 registry-only；
2. `RepoBotToken` 读路径先探测 `grape_t_repo_credentials`（rc）关系/契约列，缺列不发必然失败的 SQL；legacy 回落仅在该列确实物理存在时执行；
3. 启动阶段对同类契约漂移输出一次明确 ERROR（表/列/期望迁移版本/修复命令），`GRAPE_SCHEMA_SELFCHECK_STRICT=1` 可 fail-fast；
4. 跨域视图同步清单/白名单纳入 `grape_t_plugin_registry` 与 `grape_t_repo_credentials`（owner 各为 mgmt/insight），部署顺序固化为「迁移 → `domain_view_freshness.py --repair` → 重启进程」。

## 范围

In：`plugin_state` 列探测与一次性告警；`token_resolver` rc/legacy 读侧探测；`db_setup` `_check_schema_contracts()` 启动自检；`sync_domain_views.py` per-table owner；`view_create_missing_allowlist.txt`；`configs/table_ownership.json` rc 视图段修正；insight public rc schema 探测原语；mgmt public legacy 物理列探测；测试。

Out（与原 Spec 一致）：不删 legacy 列/分支；不改三档可见性语义；不在请求路径/自检自动写生产数据（rc 回填仍走 `scripts/backfill_repo_bot_credentials.py` SRE 受控流程）；不重复 #6240/#3740 的展示、缓存、限频工作。

## 成功标准（验收）

- 缺列场景每进程只产出一条含表名/列名/期望迁移版本/修复命令的告警，请求次数增加不新增告警；
- `plugin_state` 过滤名单读取缺列时 fail-closed 返回 None（不执行必然 1054 的 SQL）；
- rc 关系/列缺失时 `RepoBotToken` 跳过 rc 查询并一次性告警；legacy 物理列缺失平台（如 gitee/gitlab 无列）不发 SQL 直接返回空；
- 启动自检：契约不一致输出 ERROR；strict 模式 fail-fast；
- 既有测试全通过；新增用例覆盖上述行为。

## 关联

#6240（registry-only 刷屏症状，本单修根因）、#3740（已完成缓存/限频，本单补 schema 自检与读侧探测）、#6604（被系统取消的同题单，不重复处理）。
