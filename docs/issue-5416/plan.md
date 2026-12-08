# Plan: Issue #5416 四类素材聚合 + PR/事件双路兜底

## 改动落点

| # | 文件 | 改动 |
|---|------|------|
| 1 | `src/domains/runtime/review_materials.py` | 新增纯函数素材聚合：`collect_review_materials` / `build_conclusions` / `render_review_report` |
| 2 | `src/api/git_repo_api.py` | 新增 `POST /{owner}/{repo}/review-materials`（`gitrepo_review_materials`）统一入口 |
| 3 | `tests/runtime/test_issue_5416_review_materials.py` | 纯函数回归：双路拉取 / 缺失提示 / 来源标注 / 无 PR 回归 |
| 4 | `tests/api/test_issue_5416_review_materials_api.py` | 入口接线回归：双路拉取、缺失提示、来源标注、无 PR 行为不变 |
| 5 | `tests/api/test_openapi.py`、`help/api/10-git-repos.md`、契约基线 | 契约登记与文档 |
| 6 | `docs/issue-5416/*` | Spec / 方案 / 任务拆解 |

## 关键设计

### 1. 默认拉档范围与 PR 分支

- 基线（无 PR）：只取 Issue 详情 + Issue 评论 + 技能文档；不请求 PR 与事件 detail，
  行为与既有 intake 一致。
- 含 PR：在基线之上追加 PR 详情 + PR 评论 + 事件 detail（`payload` / `result` /
  `agent_logs`）。PR 评论默认拉取，PR 元信息随评论一起取，文件清单按需开启。

### 2. 缺失兜底

按素材类别聚合，任一来源缺失生成显式提示条目：

| 缺失类别 | 影响结论段落 |
|----------|--------------|
| Issue 详情 | 问题背景 / 需求描述 |
| Issue 评论 | 需求讨论 / 澄清 |
| PR 评论 | QA 审查结论 / 代码变更讨论 |
| 事件 detail | 执行过程 / 异常分析 |
| 技能文档 | 流程规范 / 技能约定 |

拉取异常同样转成缺失提示并保留错误摘要，不静默跳过。

### 3. 来源标注

每条素材带 `source` + `source_label`；每条结论必须声明来源（`sources`），
渲染时统一追加「（来源：…）」。来源缺失/未知按 400 显式拒绝（
`CONCLUSION_SOURCE_REQUIRED` / `CONCLUSION_SOURCE_UNKNOWN`），不允许无来源结论进入报告。

### 4. 事件 seq 解析

优先级：调用方显式 `event_seq` → 同 PR 最新 qa a2a 事件 → 同 Issue 最新事件。
均无命中时记事件素材缺失。

### 5. 复用边界

聚合逻辑与报告渲染在 runtime 域纯模块中完成；API 层只负责 token/上游取数与事件详情组装，
便于其它 intake 复用同一实现，避免配方各自复制。

## 测试

```bash
python3 -m pytest tests/runtime/test_issue_5416_review_materials.py \
  tests/api/test_issue_5416_review_materials_api.py -q
python3 -m pytest tests/api/test_openapi.py tests/api/test_api_docs_sync.py -q
make lint && python3 scripts/check-arch.py
```

## 风险与缓解

| 风险 | 缓解 |
|------|------|
| 追加拉取放大请求量 | 仅含 PR 时追加；PR 评论分批复用现有上限；PR 文件默认不拉 |
| 事件 detail 数据量大 | 复用 `events detail` 的 agent_logs 上限投影 |
| 无 PR 链路回归 | 纯 Issue 分支不请求 PR/事件，新增回归用例锁定 |