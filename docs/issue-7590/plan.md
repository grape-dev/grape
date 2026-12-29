# Plan: Issue #7590 — project info 降级路径兜底

## 改动模块
- `src/domains/runtime/project_info/builder.py`
- `tests/runtime/test_project_info_builder.py`
- `tests/runtime/test_project_info_degraded.py`

## 实现路径
1. 新增 `_degraded_paths`：git tree → GitCode API → 本地 worktree 兜底，返回路径与来源。
2. 新增 `_fetch_readme`（本地 worktree / bare mirror 优先，失败走 GitCode contents API）与 `_parse_readme_text`（标题 / 技术栈线索 / 功能 / API / 目录说明）。
3. 新增 `_degraded_capabilities_md` 产出 Tech Stack / Supported Features / API Endpoints；无 README 时显式标注「未获取到 README」。
4. 补全 `_CODEGRAPH_UNINDEXED_MARKERS` 并让空章节判为 `_codegraph_unindexed`；正常路径检查核心章节。
5. 新增 `_degraded_note` 统一中文降级提示（来源 + 建议安装 codegraph 获取完整图谱）。
6. 降级分支将 README 标题/目录说明接入 graph，并改用 `_degraded_capabilities_md` 填充 capabilities。

## 测试
- 无 codegraph + 有 README：Tech Stack / Features / API / graph 标题与目录说明有实质内容。
- 无 codegraph + 无 README / 无 token：capabilities 显式标注「未获取到 README」，`meta.note` 含建议。
- codegraph 在但索引缺失（含 isn't available / no .codegraph index / not initialized / 空章节）：`degraded=true`。
- codegraph 正常路径不回退，`degraded=false`、`note=""`。