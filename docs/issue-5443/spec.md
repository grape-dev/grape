# Spec: Issue #5443 跨流水线移交默认指令按目标场景节点语义适配

> 来源：Issue Agent Spec（评论 id=206729351 / v2 目标分支确认 206730701）

## 目标
- 跨流水线移交给接收节点的默认指令尾句，随目标场景 issue 节点所绑技能自适应。
- 不再固定断言「请快速复核后流转至 issue 确认 Spec」，避免在复盘/评审类场景误导接收节点。

## 范围
- In：
  - 集中维护「节点技能 -> 尾句语义」映射（单处、可扩展）。
  - 覆盖需求中心 `issues/{id}/handoff`、webhook `_cross_pipeline_handoff` 空 context 兜底、续跑重入。
  - 中英文前端词条 `a2a_context` 同步校准（该词条当前无前端引用点，仅作一致性维护，显示效果不依赖此改动）。
- Out：
  - 移交路由、目标场景解析、vod 节点校验、幂等/30s 防连点、事件留痕。
  - 目标场景本身解析逻辑与节点技能解析（已有 `get_pipeline_config` nodes）。

## 行为映射
| 目标 issue 节点技能 | 类别 | 尾句 |
|------|------|------|
| `issue-cli` / `issue` 等 | 开发类 | `请快速复核后流转至 issue 确认 Spec。`（原行为不回退） |
| `flywheel-review` 等 | 复盘/评审类 | `请快速复核后流转至 issue 复核确认既有产出/结论。` |
| 无法判定 / 无技能 | 兜底 | `请快速复核后流转至 issue，并按目标场景节点语义执行。` |

## 验收标准
- [ ] issue 节点绑 `flywheel-review`：context 不含「确认 Spec」，改为「复核确认既有产出/结论」。
- [ ] issue 节点绑 `issue-cli`：保留「确认 Spec」语义，原行为不回退。
- [ ] 技能/节点无法判定：输出含「按目标场景节点语义执行」兜底。
- [ ] 映射单处集中维护，新增技能可扩展。
- [ ] 两条 handoff 路径均有单测覆盖；路由/解析/幂等行为不变。
- [ ] 续跑/重入基于持久化 carried_context 重新生成 context 时继承新尾句（每次经同一 `resolve_issue_handoff_instruction` 生成，不持久化旧文案）。
- [ ] `configs/pipelines.json` 既有 dev 类 issue 节点技能（`iac-issue` / `skill-issue` / `blog-issue` / `org-intake-cli` / `issue-advance` 等）命中开发类，保留「确认 Spec」原行为。