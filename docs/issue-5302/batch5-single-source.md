# Issue #5302 批次 5：F-C 单一真源（平台行唯一可写事实）

目标分支 `dev`。本批与批次 1 合并为同一个 PR #2854（同一分支 `feat/issue-5302-fc`，两批同一次
上线）；批次 1 的独立 PR #2793（目标 `weekly-mys`）已关闭、被 #2854 取代。批次 6（F-B）/批次 7（F-A）
不在本批。

## 改动

- **平台行承载 webhook 五个声明位**：`grape_t_repo_platforms` 新增
  `webhook_action_map` / `webhook_body_paths` / `webhook_content_key_paths` /
  `webhook_redact_keys` / `webhook_object_family_paths`（JSON 文本列，模型 + 初始建表 DDL +
  存量库 `register_migration` 202612020001）。批次 1 只把声明位写进卡文件，未落表模型，
  导致 `importer._validate` 判「未知配置键」整条拒绝平台配置；本批同时修复该导入缺口。
- **卡文件降级为「内置默认 + 首次种子」**：配置导入对五个声明位只在平台行为空时播种
  （`_SEED_ONCE_DEFINITION`），此后改平台行不会被下一次文件导入冲回；代码内置默认补齐
  gitee 卡与四个平台的 webhook 声明位，`configs/platforms/*.json` 目录缺失仍可起卡。
- **bot 身份单一真源**：`get_global_bot_token_for` 只读平台行密文；legacy meta / 种子文件
  仅在一个函数 `_legacy_platform_bot_seed` 中做首次回填（回填后平台行即事实源）。
  删除 `_falls_back_to_pool`、`GLOBAL_BOT_USERNAME_SOURCES` 单值源直读链、
  `global-bot-token.json` 扁平键运行期直读（`_read_gbt_file_field` /
  `_read_gbt_file_usernames` / `_GLOBAL_BOT_FILE_FIELDS`）。
- **数据迁移**：`register_migration` 202612020002 把 meta 明文 bot token/username
  一次性加密搬进平台行；迁移前的平台行状态（密文/空）与 meta 键名写入
  `platform_bot_seed_rollback_v1`（不复制明文令牌）。幂等：平台行已有值不覆盖、
  快照已存在不重写。

## 验收断言覆盖（批次 5）

| 断言 | 本批状态 | 落点 |
|---|---|---|
| 20 | 已覆盖（扩展） | 改平台行 bot_username 后 60s 缓存内 `get_global_bot_usernames_for` / `get_all_bot_usernames` 同源可见 |
| 22 | 已覆盖 | `configs/platforms/*.json` 目录缺失时由平台行 + 代码内置默认起卡；改平台行后 token/username 两域 60s 一致；`get_global_bot_token_for` 直读链只剩一处 `_cached_get_meta` 调用点 |
| 14 | 更新 | 本文件记录批次 5 的覆盖自查 |

## 迁移与回滚

- 上线顺序：本 PR #2854 一次上线（批次 1 + 批次 5 在同一分支/同一提交）。两批都改卡加载/
  平台行读取，已在本分支内合并，不再走跨分支 rebase；后续与 `dev` 冲突时 rebase 到 `dev` head。
  迁移 `202612020001`（平台行加列）/ `202612020002`（meta → 平台行回填）同批执行，先 001 后 002。
- 迁移由启动执行器按版本号幂等执行；coding 不改生产库、不滚动进程、
  不做 A4 灰度（由 sre/人工执行）。
- 回滚：按 `platform_bot_seed_rollback_v1` 恢复平台行迁移前状态（本批不删除/不改写 meta
  原键，故也可直接按 meta 键名取回原值）；代码回滚到本批之前即可。列只增不删，回滚无数据丢失。

## Shadow compare 与 7 天对账

- 切换前：对四个平台、同一动作集合跑新旧分类 shadow compare，差异为 0 再切。
- 切换后 7 天：对账 `event_skipped` 分原因计数、`self_loop` 占比、四平台同类事件路径
  一致率、`events` 派单量环比；重点确认 Gitee/GitHub 的 `self_loop` 未因删除跨平台
  pool 回落而下降（删除的是串号来源，不是本平台 bot 身份）。
- 若发现 `no_rule` / `self_loop` 异常，按快照回滚 bot 身份，并核对平台行 `bot_username`。
