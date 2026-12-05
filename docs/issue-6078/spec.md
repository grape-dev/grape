# Spec: Issue #6078 — 文档型仓库项目基线恒为 degraded

## Objective

让 project-info 基线生成器对以 `.md` / `SKILL.md` 为主体的文档型仓库产出可用「文档基线」：
索引 Markdown 标题层级、章节锚点与文件间链接，映射进 `project-graph.md` / `project-capabilities.md`，
`meta.baseline_kind=docs`、`meta.degraded=false`，不再恒定 degraded。

## Scope

### In

- Markdown 轻量索引：标题层级、章节锚点、文件间链接（不做全文/向量检索）。
- 无代码文件的仓库（文档型）产出文档基线：文件清单 + 章节结构 + 链接关系。
- `meta.baseline_kind`：代码仓 `code`，文档仓 `docs`。
- degraded note 明确「无代码文件，仅文档结构」并给替代命令。
- 文档型、混合型、纯代码仓库测试。

### Out

- 不改现有代码文件索引逻辑与代码仓产物结构。
- 不引入语义检索/向量库。
- 不改下游 VOD 降级流程。

## Acceptance

- 文档型仓库 `meta.degraded=false` 且 `meta.baseline_kind=docs`，图谱含 Markdown 章节结构。
- `project-graph.md` / `project-capabilities.md` 对文档型仓库非空，含文件清单与章节层级。
- 纯代码仓库行为不回归（`baseline_kind=code`，产物结构不变）。
- degraded note 明确「无代码文件，仅文档结构」并给替代命令。
- 新增文档型/混合型测试，现有测试通过。

## Target Branch

`weekly-mys`。