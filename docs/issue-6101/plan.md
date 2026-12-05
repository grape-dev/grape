# Plan — Issue #6101

## 方案概述
在目标实现仓声明（配置层）与 coding 派发（校验 + 注入层）各加一层，全部复用既有
`advanced_options` / `linked_repos` / A2A skip 留痕机制，避免新增 DB 列与迁移。

## 模块改动
1. 新增 `src/domains/runtime/engine/target_repo_dispatch.py`（纯逻辑主模块）：
   - `resolve_target_repo(repo_key, scene_id)`：解析目标实现仓与基础分支。
   - `extract_spec_requirements(spec_text)`：从 Spec 文本提取语言/模块路径声明。
   - `merge_requirements(...)`：合并场景显式声明与 Spec 文本声明。
   - `evaluate_coding_target_dispatch(...)`：目标仓能力校验，返回
     `allow | block | fallback_issue`。
   - `augment_linked_repos_with_target(...)` / `inject_target_repo_env(...)`：注入。
   - 能力探测默认走 `VcsApiClient.get_file`（marker 文件 + 模块路径候选），可注入
     `probe` 便于单测。
2. `src/domains/runtime/routes/webhook.py`：`/api/a2a` 在 coding 派发建事件前调用
   `evaluate_coding_target_dispatch`；block/fallback 走既有 skip 响应留痕；allow 且目标仓
   与宿主仓不同时写入 `evt["_env_extra"]` 注入目标仓 env。
3. `src/domains/runtime/pipeline/event_pipeline.py` 与
   `src/domains/runtime/engine/direct_executor.py`：构建 `GRAPE_LINKED_REPOS` 时并入
   目标实现仓并注入 `GRAPE_TARGET_REPO*`，direct / worker 两路径同源。

## 关键设计决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 不匹配行为 | 阻断 / 回退 issue | 默认 block + 可配置 fallback_issue | 避免先派发再失败的空跑 |
| 目标仓声明落点 | 新增 DB 列 / advanced_options | advanced_options | 零迁移、复用现有读写口径 |
| 无声明时 | 报错 / 回退宿主仓 | 回退宿主仓 | 向后兼容旧场景 |
| 校验读取失败 | fail-open / fail-closed | fail-closed（仅声明了目标仓+要求时） | 无法证明匹配就不放行错误落点 |

## 测试
- `tests/runtime/test_issue_6101_target_repo_dispatch.py`：
  - 解析目标仓（显式字符串/对象、linked_repos role、宿主仓回退）。
  - 注入目标仓 env 与 linked_repos 合并。
  - Spec 要求提取。
  - 校验：语言缺失/模块缺失 → block；fallback_issue 配置 → fallback；匹配 → allow；
    无目标仓 → allow 且不探测。
- A2A 集成：block 时 `event_skipped` 留痕、不建 coding 事件；allow 时注入 env。