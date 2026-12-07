# Plan — Issue #6101

## 方案概述
在目标实现仓声明（配置层）与 coding 派发（校验 + 注入层）各加一层，全部复用既有
`advanced_options` / `linked_repos` / A2A skip 留痕机制，避免新增 DB 列与迁移。

## 模块改动
1. 新增 `src/domains/runtime/engine/target_repo_dispatch.py`（纯逻辑主模块）：
   - `resolve_dispatch_context(repo_key, issue_number, scene_id)`：单次解析
     scene_id + advanced_options + 目标仓（收敛重复读库）。
   - `resolve_target_repo(repo_key, scene_id)`：兼容入口。
   - `extract_spec_requirements(spec_text)`：章节化提取语言/模块声明，支持
     **中文表格 / Affected Modules 章节 / Tech Stack bullet**；解析前先把平台
     评论里的字面量 `\n`/`\r\n` 归一为真实换行；URL 与正文文件名不计为硬模块要求。
   - `merge_requirements(...)`：合并场景显式声明与 Spec 文本声明。
   - `evaluate_coding_target_dispatch(...)`：目标仓能力校验，返回
     `allow | block | fallback_issue`；描述性模块不可探测、或 Spec 文本非空却
     提不出任何可探测要求时返回 `target_repo_requirements_unverified`（fail-closed，
     提示显式 required_modules），不静默放行。
   - 目标仓内联分支（`repo:branch`，分支名可含 `/`）先按 provider 前缀判定再
     切末段分支，避免 `feat/issue-N` 之类分支被整串当畸形 repo_key。
   - `augment_and_inject_target(...)`：**单一 helper** 收敛 resolve→augment→inject，
     event_pipeline / direct_executor / webhook 三入口共用；失败打
     `GRAPE_TARGET_REPO_DEGRADED` 降级标记。
   - 能力探测默认走 `VcsApiClient.get_file`（marker 文件 + 模块路径候选），支持
     monorepo 子包根（`apps/web` 等），可注入 `probe` 便于单测。
2. `src/domains/runtime/routes/webhook.py`：`/api/a2a` 在 coding 派发建事件前调用
   `evaluate_coding_target_dispatch`；block/fallback 走既有 skip 响应留痕（可读 message
   走 `message=` 关键字，避免被 reserved 过滤）；allow 时注入目标仓 env 并打
   `_target_repo_gated` 标记；门禁自身异常打 `_a2a_degraded` 降级标记。
3. `src/domains/runtime/pipeline/event_pipeline.py` 与
   `src/domains/runtime/engine/direct_executor.py`：构建 `GRAPE_LINKED_REPOS` 时经
   `augment_and_inject_target` 并入目标实现仓并注入 `GRAPE_TARGET_REPO*`，direct / worker
   两路径同源。
4. `src/domains/runtime/pipeline/event_pipeline.py` 的 `_coding_target_repo_gate`：
   在 `_enqueue_pipeline_task` 兜底判定，**覆盖 events redispatch / 订阅 / 排队 drain**
   等非 `/api/a2a` 入口（webhook 已过门禁的事件带 `_target_repo_gated` 不重复探测）。
5. `src/kernel/prompt_builder.py`：coding prompt 透出目标实现仓（`GRAPE_TARGET_REPO*`）
   并声明其为实现落点（在目标仓 worktree 改代码、push、建 PR），宿主仓仅承载 Issue。

## 关键设计决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 不匹配行为 | 阻断 / 回退 issue | 默认 block + 可配置 fallback_issue | 避免先派发再失败的空跑 |
| 目标仓声明落点 | 新增 DB 列 / advanced_options | advanced_options | 零迁移、复用现有读写口径 |
| 无声明时 | 报错 / 回退宿主仓 | 回退宿主仓 | 向后兼容旧场景 |
| 校验读取失败 | fail-open / fail-closed | fail-closed（仅声明了目标仓+要求时） | 无法证明匹配就不放行错误落点 |
| Spec 为中文描述性模块 | 静默放行 / 要求显式配置 | `requirements_unverified`（默认 block，可回退 issue） | 无法自动探测就不静默放行，提示显式 required_modules |
| 目标仓落点 | 仅写 env 不消费 / 真落点 | 并入 linked_repos worktree + coding prompt 明示实现落点 | 目标仓由既有 linked-repo 链路初始化，coding 在该仓出 PR |

## 测试
- `tests/runtime/test_issue_6101_target_repo_dispatch.py`：
  - 解析目标仓（显式字符串/对象、linked_repos role、宿主仓回退）。
  - 注入目标仓 env 与 linked_repos 合并。
  - Spec 要求提取。
  - 校验：语言缺失/模块缺失 → block；fallback_issue 配置 → fallback；匹配 → allow；
    无目标仓 → allow 且不探测。
- A2A 集成：block 时 `event_skipped` 留痕、不建 coding 事件；allow 时注入 env。
- 非 `/api/a2a` 入口：直接驱动 `_enqueue_pipeline_task`（events redispatch /
  PR 订阅同口径），断言阻断返回空 + `event_skipped` 留痕 + 事件置 failed 且带
  `_fail_diag.code`。