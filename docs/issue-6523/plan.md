# Issue #6523 方案与任务拆解

## 方案

1. 资产与生成脚本
   - `scripts/build-cli-reference-cards.py` 遍历 `--skills-root`（默认 `.grape/skills`）下的 `<role>/**/references/grape-cli-reference.md`，提取 fenced code 与命令表格中的 `grape` 命令，按命令路径（首个 `--` 之前）去重，保留首见示例与表格说明。
   - 每个职责再注入通用平台闭环命令（tasks current/complete、issues detail、评论 list/create、a2a handoff），保证 chat 等命令卡未覆盖收尾流程的职责也能完成任务。
   - 表头吸收 `grape-cli-installation.md` 的关键约束：会话 token、禁 `pip install grape`、官方源安装、`grape refresh`。
   - 生成结果写入 `assets/cli-reference/`，无时间戳，`--check` 用于幂等/漂移门。

2. 物化原语（`skill_materialize.py`）
   - `is_soul_only_task(skill_name, env, evt)`：skill 空 + `GRAPE_SOUL_NODE=1`（worker env）或 `evt._soul`（direct）。
   - `read_cli_reference_asset(role)`：白名单职责名 + 资产目录（`GRAPE_CLI_REFERENCE_ASSETS_DIR` 可覆盖）。
   - `materialize_cli_reference_card(skills_root, role)`：内容相同跳过，否则 tmp + `os.replace` 原子写。
   - `cli_reference_pointer_line(path)`：唯一一行 prompt 指针。

3. 两条派发链
   - worker `_materialize_worker_skill`：soul-only 分支物化卡 → 注入 `DEVOPS_SKILLS_DIR` → 追加指针；缺卡仅 `log.warning(cli_reference_card_missing ...)` 后返回，不进入技能回退。
   - direct `_materialize_direct_workdir`：同样分支，补齐 `{{SKILL_DIR}}` 替换并写入 `_skill_consistency`（unbound）后提前返回；skill/老场景继续走原路径，零改动。

## 依赖与风险

- **依赖 #5999 Soul 派发链**：本仓库 `main` 当前未包含 #5999（其 PR #3005 关闭未合并，仅 `origin/feat/issue-5999` 有 Soul 解析与 `GRAPE_SOUL_NODE`）。本实现按 #5999 已确立的契约消费 `GRAPE_SOUL_NODE=1` / `evt._soul`：Soul 落地后自动生效；未落地时该特性处于休眠态（不会有 soul-only 任务进入分支），不影响老场景与技能节点。
- 资产目录需随发布包分发；worker 部署为同仓时可直接读取。缺失时降级留痕，不阻断。
- 生成脚本依赖 `scripts/sync_skills.sh` 先同步官方技能树；缺域命令卡时输出告警而非伪造内容。

## 任务拆解

| # | 任务 | 产出 |
|---|------|------|
| 1 | 生成脚本与六份资产 | `scripts/build-cli-reference-cards.py`、`assets/cli-reference/*.md` |
| 2 | 物化 helper | `skill_materialize.py` 新增取卡/原子写/判定/指针 |
| 3 | worker 链接入 | `agent._materialize_worker_skill` soul-only 分支 |
| 4 | direct 链接入 | `event_pipeline._materialize_direct_workdir` soul-only 分支 |
| 5 | 回归测试 | `tests/runtime/test_issue_6523_cli_reference_card.py` |
| 6 | 文档 | `docs/issue-6523/{spec,plan,task}.md` |