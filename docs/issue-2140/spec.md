# Spec: Issue #2140 — 空仓库时项目基线 degraded 原因不可区分（coding 落地）

> 来源：issue 节点 Spec 评论 200276192 | 开发基线：`dev-liufei`（本流水线注入 `GRAPE_WORK_BRANCH`）

## 目标
`repos project info` 降级结果在 `meta` 中新增机器可读原因码 `degraded_reason`，区分「空仓库(no_source)」与「真实分析失败」，调用方无需额外 tree/contents 探测。

## 实现要点
1. `src/domains/runtime/project_info/builder.py`：meta 新增 `degraded_reason` 枚举 `no_source` / `worktree_prepare_failed` / `codegraph_unavailable` / `analysis_error` / `unknown`。
2. 空仓判定前置到分析工作树准备之前（branches 为空 / default_branch 不存在 / 无提交 三信号），且先于 codegraph 可用性门。
3. `note` 首句声明原因类别；`degraded` 语义不变（向后兼容）；非降级时 `degraded_reason` 为空串。
4. 单测覆盖空仓、worktree 失败、codegraph 不可用、分析异常、未知回退（lock lost）路径。
5. `help/api/02-repos.md`（权威）+ `docs/openapi/02-repos.md` 补充 `degraded_reason` 字段说明；CLI 仅透传，不改接口。

## Out of Scope
- 技能侧按原因码降级与空仓 bootstrap（#2143）；#1374（degraded 语义）、#735（runbook 判定口径）不重复改动。

## 测试 seam
`build_project_info(repo_key)` 公开函数：断言返回 dict 与落盘 `.metadata.json` 的 `degraded_reason`/`note`，不测内部实现。

## 验收
- 空仓 → `degraded=true` + `degraded_reason=no_source`，note 首句写明「仓库为空」，不再出现 analysis worktree prepare failed。
- 非空仓 worktree 失败 → `worktree_prepare_failed`；codegraph 缺失/未索引 → `codegraph_unavailable`；探测失败不误判 no_source；未知回退 `unknown`。
- 现有测试全部通过。