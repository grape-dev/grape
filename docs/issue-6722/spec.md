# Issue #6722 — CLI 命令卡物化扩展：外部 skill（无自带 CLI references）也注入职责命令卡

> 扩展 #6523（Soul 节点自动物化职责 CLI 命令卡）。本文档是该行为的现行成文依据；
> `docs/issue-6523/spec.md` 的「仅 soul-only」「skill 节点零卡零指针」描述自本 Issue 起
> 被下列两分支判定取代。

## 目标

任意外部 skill 经标准上传上架（skill_id 落库）后，无需自带 `grape-cli-reference.md` /
`grape-cli-installation.md` 即可获得职责 CLI 命令卡，直接用 grape CLI 完成平台闭环
（查任务 / 回评论 / `grape tasks complete` / 建 PR），适配成本归零。

## 判定（needs_cli_card 两分支）

- **分支 A（soul-only，#6523 口径不变）**：skill 空 + Soul 标记 → 发卡 + 指针；
- **分支 B（新增，外部 skill）**：skill 非空 且 技能包 `references/` 下
  `grape-cli-reference.md` 与 `grape-cli-installation.md` **均不存在** → 发卡 + 指针；
- 官方技能（自带任一文件）→ 不发卡、不加指针，prompt 逐字节不变。

判定入参必须是**实际落盘的有效技能名**（worker 用 `_final_skill`，direct 用
`_mat["skill_name"]`）——#617 异名回退场景按请求名探测会把官方回退误判为「未自带」
（CS5-16，回归用例 `test_worker/direct_fallback_official_checker_no_card`）。

## 自带文件清单（CLI_REFERENCE_SHIPPED_FILES）取舍

`grape-cli-reference.md`（命令全集）与 `grape-cli-installation.md`（认证/安装引导）
任一存在即视为自带（2026-12-14 作者确认口径：安装引导也足以让 agent 找到 CLI 使用路径，
不重复发卡）。仓库内仅带安装文档的 org 技能（org-intake-cli 等 3 个）按此不发卡；
如需收紧为「仅命令全集」，改 `CLI_REFERENCE_SHIPPED_FILES` 一处即可。

## 实现约束

- 发卡+指针单一出口 `emit_cli_card_pointer(prompt, skills_root, agent_type, skill_name="")`
  （CS1-14：worker/direct × soul-only/skill 四调用点共用；缺资产降级留痕
  `cli_reference_card_missing`，不阻断）；
- 指针 = 原两行 + 追加行「涉及平台操作……一律用本卡中的 grape 命令执行」（CS2-07：
  独立成行、措辞通用化，soul-only 无技能场景不提「技能中」）；
- 卡资产与 `CLI_REFERENCE_ROLES` 角色集合不变；非角色降级不阻断。

## 验收

- AC1（扩展自 #6523 AC1）：分支 A/B 命中后沙箱存在
  `_cli-reference/cli-reference-{agent_type}.md`，prompt 恰一行指针；
- AC2（取代 #6523 AC2）：官方技能（自带任一 CLI 指导文件）零卡零指针，prompt 逐字节
  不变；#617 异名回退到自带卡检查器同样零卡零指针；
- AC3：老场景（无 Soul、官方技能）行为不变；
- AC4：缺资产降级留痕 `cli_reference_card_missing`；
- AC5：实机验证见 PR #3709 评论（预览栈四案例矩阵 + opencode 实跑：外部 skill
  自动物化卡片、agent 实读卡并用 grape CLI 完成平台操作）。
