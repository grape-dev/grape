# 两轴审查指南（QA-MattPocock）

> 内化 mattpocock `code-review`：两轴并行子代理（Standards vs Spec），分轴报告，防一轴掩盖另一轴。

## 为什么两轴分离

一个变更可能通过一轴但挂另一轴：
- **Standards pass, Spec fail**：每行都合规范，但实现的是错误的东西。
- **Spec pass, Standards fail**：完全按需求实现了，但破坏项目约定。
分轴报告 → 不合并排名，防止一轴掩盖另一轴。

## Standards 轴

**源**：
1. 仓库写规范的文件（`CODING_STANDARDS.md` / `CONTRIBUTING.md` 必查）；
2. **Fowler 异味基线**（即使仓库没文档也适用，恒为判断项非硬违规）：
   - 神秘命名 / 重复代码 / Feature Envy / 数据泥团 / 原始迷恋 / 重复 switch / 霰弹枪修改 / 发散式修改 / 投机通用 / 消息链 / 中间人 / 拒绝继承。

**规则**：
- 仓库规范 > 基线；仓库认可基线的某个"异味"→ 压制该条。
- 判断项（标注"可能 Feature Envy"）不是硬违规。
- 工具已强制的跳过。
- 报告每条：读出"是什么 → 怎么修"，对 diff 命中处引用 hunk。

## 契约六面门（条件触发，Standards 轴子节）

**触发**：diff 触及 plugin.json / manifest.json、CLI 子命令表、OpenAPI 或 JSON Schema、MCP 工具声明、SKILL.md frontmatter、版本号；或 Issue 带有契约类标签。未触发 → 报告标注「未涉及契约面」并跳过。

| 面 | 检查项（简述） | 证据要求 | 规则编号（唯一事实源） |
|---|---|---|---|
| 字段契约 | 字段名、类型、必填/可空、默认值、错误码与 Spec/schema 一致；破坏性变更显式标注 | schema diff 或请求/响应样例 | plugin-tester C-1 / C-2 |
| 参数校验 | 上下界、枚举、互斥、格式；失败返回码与错误信息；超时与幂等 | 用例输入输出 | plugin-tester C-3 / C-9 / T-1 / T-2 |
| 命令行子命令 | 子命令注册、参数名、帮助文本、退出码、向后兼容别名 | `--help` 与执行记录 | plugin-tester C-7 / T-3 |
| MCP 工具注册 | 工具名、schema、描述、transport、compat.engines、权限声明 | manifest 抽样 | plugin-tester C-8 |
| 插件链路 | adapters ↔ commands ↔ credentials ↔ permissions 引用一致；无凭据明文；上传/安装/回滚/下架路径可执行 | manifest 抽样 + 链路执行记录 | plugin-tester L0-4 / C-1 / C-4 / C-5 / C-6 / C-10；plugin-publish 四步②③④ |
| 技能市场一致性 | semver、manifest 与 SKILL 版本一致、发布回验 name/version/scope/id、下架指纹校验 | 发布回验记录 | plugin-tester L0-3 / L0-5；plugin-publish 四步③④ |

**判定**：六面各有结论；未观察项标 `unobserved`，不得判通过；任一面失败 → 打回 coding。规则正文以 `plugin-tester/references/tester-checklist.md` 与 `plugin-publish` 发布四步为唯一事实源，本表只引用编号，不复制正文。

## Spec 轴

**源**：originating issue / Spec（mattpocock 版，含用户故事/决策/Out of Scope）。
**规则**：
- 找 Spec：commit 关联 Issue → Spec 评论/文件；没找到先问用户；无 Spec → 跳过并注明。
- 报告三类：(a) Spec 要求但缺失/部分（引 Spec 行）；(b) diff 中未要求的（scope creep）；(c) 实现可疑。

## 聚合报告模板

```markdown
[QA Agent] 两轴审查报告

## Standards
{分轴结果：per file/hunk，每条引规范或命名异味；<400 词}

### Contract（契约六面，仅触发时）
| 面 | 结论 | 证据 |
|---|---|---|
| 字段契约 | pass / fail / unobserved | {证据或未观察原因} |
| 参数校验 | pass / fail / unobserved | {证据或未观察原因} |
| 命令行子命令 | pass / fail / unobserved | {证据或未观察原因} |
| MCP 工具注册 | pass / fail / unobserved | {证据或未观察原因} |
| 插件链路 | pass / fail / unobserved | {证据或未观察原因} |
| 技能市场一致性 | pass / fail / unobserved | {证据或未观察原因} |

> 未触发契约面 → 写「未涉及契约面」并跳过；`unobserved` 不得判通过。

## Spec
{分轴结果：缺失/越界/可疑；引 Spec 行；<400 词}

**汇总**：Standards {n} 项（最差：{..}） | Spec {m} 项（最差：{..}）
**Merge Danger**：Door {one-way|two-way} | Blast Radius {..}
```

## Merge Danger 门

- **Door**：one-way（不可逆/难回滚）还是 two-way（可廉价回滚）。涉及破坏性动作/难逆决策 → one-way。
- **Blast Radius**：变更潜在影响面（布局移动、消费者破坏、响应式等）。
- 报告末尾显式标注，供人工合入决策。

## 分流

- 发现需修 → A2A coding-mattpocock（agent=coding，带两轴清单），回 coding 修复后复审。
- 通过 → 评论合入提示（本场景无 sre，人工合入/部署）。