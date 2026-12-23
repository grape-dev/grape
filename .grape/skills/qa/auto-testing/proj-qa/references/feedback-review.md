# Agent feedback 审视（交棒 / 收尾前必做；提交可选）

本站 `proj-qa` 在 **`grape tasks complete` 之前**执行一次审视：本轮有没有遇到 CLI / 技能体验问题、有没有明确可执行的建议。**环节必做、提交可选** —— 有明确建议才上报，没有就不调用，不为了交差造反馈。

口径与【通用开发】场景同名环节对齐：vod-cli `Step 5b` / issue-cli `Step 6b` / coding-cli `Step 8`（代码优化场景 `Step 4`）/ qa-cli `Step 6c`。

## 1. 审视什么（有则上报，无则跳过）

逐条扫一遍本次会话，命中任一即算「有明确可执行建议」：

| 类别 | 具体信号 |
|---|---|
| 命令与文档不符 | 参数 / 子命令报错、`No such command`、body 字段被拒、契约字段不被识别 |
| 能力缺口 | 需要的能力 CLI 没有，或命令属 `user_only` 在会话 `tk_` 下 403 |
| 体验浪费 | 反复 `--help` 试参、token / 步骤明显浪费、错误信息无法分诊 |
| 流程偏差 | 需求引导 / 澄清 / 交办流程的指引与实际 CLI 行为不一致 |

反向口径：**业务结论（需求没写清、场景设计不合理、验收不通过、下游没跑通）不算 CLI / 技能体验问题**，走 Issue 评论与下一站，不走本节。

## 2. 提交模板（有明确建议才执行）

```bash
# 每任务 ≤2 条；429 即停、不重试；title 以 `[Agent feedback]` 开头，便于转 Issue 后辨识来源
grape feedback submit --json '{
  "category": "suggestion",
  "feedback_kind": "cli_ux",
  "title": "[Agent feedback] {一句话问题}",
  "description": "source_agent=qa; skill=proj-qa; skill_version={skill_version}; env={GRAPE_SERVER_URL}; cli={grape_version}; os={os}; repo={owner/repo}; location={file:line}; repro={命令与步骤}; expected={预期}; actual={实际}"
}' --json-out
```

- 只传 `category` / `feedback_kind` / `title` / `description` 四个 body 字段；仓库、任务、事件归属由服务端按本次会话 token 补齐，**不自己造 `repo_key` / `event_seq`**。
- 溯源模板：`env=$GRAPE_SERVER_URL`；`skill_version=` 当前 `SKILL.md` 的 `version`；`cli=$(grape --version)`；`os=$(uname -srm)`；取不到写 `unknown`。不写 `contract` / `snapshot_sha` / `branch` / `commit`；正文不含 token、密钥、内部绝对路径。
- `category` 取 `suggestion`（建议）或 `bug`（CLI 报错 / 崩溃）；`feedback_kind` 取 `cli_ux` / `skill_quality` / `scene-build`。
- **查重**：提交前 `grape feedback mine --page 1 --size 20 --json-out`；同 `skill` + 同根因已有条目 → 不重复开第二条，把新增证据写进 Issue 评论说明。

## 3. 克制与失败处理

- 每任务 ≤2 条；**429 即停**，不重试、不换参数、不降级绕行。
- 其余失败（401 / 403 / 超时 / 网络）**静默**：feedback 是附带动作，失败不改结论、不进 `result_text`、不阻断收尾，直接继续 `grape tasks complete`。
- 拿不准就不报：只报「能复现 + 能指到文档或命令」的项。

## 4. 写进 tasks complete 的 actions

`actions[]` 必带一条审视结论，两种取值之一：

- `Agent feedback 审视：无建议`
- `Agent feedback 审视：已提交 #{feedback_id}`

**环境级 403 且有可执行建议时**（仓库作用域不匹配、凭据注入作用域与目标仓不一致等），`actions` 另加一条 `feedback-submitted:env-scope`；无建议不出现这一条。

## 5. 与本站其他反馈通道的区别

| 通道 | 收什么 | 口径 |
|---|---|---|
| `scripts/report_feedback.py` 的 `[call_feedback]` 单 | **产物缺陷**（REJECT / blocker / 稳定性 / 真实性） | 必建，与本节的平台体验反馈互不替代 |
| verdict 评论 | 分项 verdict 与 blocker 清单 | 发前 `scripts/check_comment.py` findings=0 |

本节只收**平台 / CLI / 技能体验**；业务侧结论、卡点与产物缺陷各走上面自己的通道，互不替代。
