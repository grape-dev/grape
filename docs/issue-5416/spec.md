# Spec: Issue #5416 — flywheel-intake 拉档补 PR 评论与事件 detail 双路兜底

> Issue: #5416 | Developability: ready | 目标分支: weekly-mys

## 目标

让复盘链路（flywheel-review / flywheel-intake）的默认拉档范围覆盖四类素材
（Issue / PR / 事件 / 技能）。链路含 PR 号时自动补拉 PR 评论与事件 detail，
素材缺失时显式提示，复盘报告每条结论标注素材来源。

## 现状（实测）

- QA 完整审查报告落在 PR 侧评论；Issue 评论链无 QA 素材。
- `issues detail` 的事件 `result` 只有一句概要，完整素材在 `events detail`
  的 `payload` / `result` / `agent_logs`。
- 仅拉 `issues detail` + `issues comments list` 时，PR 类与事件细则系统性缺席。

## 范围

### In Scope

- 拉档入口判断链路是否含 PR 号；含 PR 时追加 PR 评论（默认）与事件 detail 双路拉取。
- 四类素材（Issue / PR / 事件 / 技能）兜底合并，缺失类别输出显式提示（缺哪类、影响哪段结论）。
- 复盘报告每条结论标注素材来源（issue 评论 / PR 评论 / 事件 detail / 技能文档）。
- 平台侧提供可复用的素材聚合能力，供所有 intake 复用；配方侧作为消费方接入。

### Out of Scope

- 不改数据模型（Issue / PR / 事件存储结构不变）。
- 不改无 PR 链路（纯 Issue）现有拉档行为。
- 不改 QA 审查逻辑/评分/判定规则。

## 实现落点

- 平台侧公共模块 `src/domains/runtime/review_materials.py`：纯函数素材聚合、缺失提示、
  结论来源标注与报告渲染，无外设依赖，可被任意 intake 复用。
- 平台侧统一入口 `POST /api/git-repo/{owner}/{repo}/review-materials`（session_only）：
  一次请求取齐四类素材并按需补拉 PR 评论 / 事件 detail，返回素材、缺失提示与报告。

## 验收标准

- [ ] 含 PR 号的复盘链路，无需人工补拉即可取到 PR 侧 QA 审查结论与事件 detail 明细
- [ ] 素材缺失时报告出现显式提示条目（缺哪类、影响哪段结论）
- [ ] 复盘报告每条结论带素材来源标注
- [ ] 不含 PR 号的链路行为不变（回归）
- [ ] 现有测试通过；新增测试覆盖双路拉取、兜底提示与来源标注