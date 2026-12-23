# Spec: Issue #7276 — 自动化任务回填 PR 受控合并通道

> Issue: #7276 | Target Branch: `weekly-mys` | 来源: Issue 评论 211201425（Spec）+ 211204547（采纳细化）

## 背景

SRE 合并门自动化链路中，同一任务在合并 QA 交付 PR 后创建回填 PR（落 `delivery.json` 等状态文件），
`pulls merge` 因「PR 由当前任务创建」被判自审自合返回 403，`publish.json` 落 `needs_manual=true`，
链路只能停人工。合并鉴权未区分「人工自审自合」与「自动化任务链上代合」。

## 目标

1. 同一任务的回填 PR，在受控白名单内允许该任务合并。
2. 白名单未配置时保持全部拦截，行为与现状一致。
3. 放行/拦截均落可追溯审计。
4. `pulls merge` 响应结构化回写 `backfill`，供下游把 `needs_manual` 置 false。

## 非目标

- 合并 QA 交付 PR 时直写回填态（Spec 方案 2，后续可选叠加）。
- 放宽 QA 结论门禁、merge readiness、冲突标记扫描、本链绑定断言。

## 设计

| 决策 | 选择 | 理由 |
|------|------|------|
| 放行判据 | 三键与：同任务 + 变更文件 ⊆ 文件白名单 + base ref ∈ 分支白名单 | 任一不成立维持现行 403 |
| 改名/迁移 | 条目旧路径（`previous_filename`/`old_path`）与新路径一并校验 | 防旧路径从基线消失而新名命中绕过白名单 |
| 白名单来源 | 环境变量 `GRAPE_BACKFILL_MERGE_WHITELIST`，`分支glob:文件glob,...`，规则间 `;` 分隔 | 默认空 = 全部拦截 |
| 审计 | `outbound_content_ledger` 记 `pr_merge_backfill_allowed`/`_denied`（任务+PR）；`merge_gate_log` 补 base/命中项/request_id | 与既有审计设施一致 |
| 回执 | 响应附 `backfill:{allowed,whitelist_hit[],audit_ref}` | 下游据此继续链路 |

## 验收标准

- [x] 白名单内同任务回填 PR 合并返回 2xx，响应带 `backfill`。
- [x] 白名单外文件 / 白名单外 base / 人工自审自合仍 403，文案与现状一致。
- [x] 未配置白名单时不读变更文件、不写审计，回归零变化。
- [x] 审计记录可追溯（任务、PR、目标分支、白名单命中）。
