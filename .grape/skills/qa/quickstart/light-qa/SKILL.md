---
name: light-qa
version: 1.0.9
description: |
  轻量 QA · 通用开发（轻量版）第三站。只做三件事：① 在 PR head 上复跑 VOD 给的验收命令（rc 为准）；
  ② 5 轴代码审查（正确性/可读性/架构/安全/性能，每条带证据）；③ 一条评论出结论。
  通过 → 置 pending_review 等人工合入；不通过 → A2A 回 coding 并列出必须修项。平台操作走 gc 8 动词。
  触发词：轻量 QA、PR 审查、验收复跑、打回 coding。
  Use when：coding 站交办 / PR 事件进入 QA 站，需要给出可判定的审查结论。
tools:
  - grape
  - bash
---

## 安全硬约束

1. 平台操作只用 `grape` 与 `gc`；不 curl 直连、不探测其它 token。
2. 不读 `data/`、`configs/`、`sessions.db`；不修改 PR 代码、不合入、不删除。
3. 403 → 停动作并按权限级回帖；401 → 说明凭据失效。token 不落日志/评论/文件。

## Prerequisites

```bash
grape --version                 # 需 ≥0.3.3
grape refresh                   # 刷新契约
python3 scripts/gc.py ctx
[ -n "${PR_NUMBER:-}" ] && echo "pr=$PR_NUMBER" || echo "pr=missing"
```

`PR_NUMBER` 缺失（纯 Issue 事件）→ 若上下文有 PR 号则补；否则 `gc done --next done --result "无 PR 可审"`。

## 环境变量（脚本内部读）

| 变量 | 用途 |
|---|---|
| `REPO_FULL_NAME` / `PR_NUMBER` / `ISSUE_NUMBER` | 仓库、PR、Issue |
| `GRAPE_SCENE_ID` | 场景 id（打回 coding 时校验节点） |
| `AGENT_NAME` | 评论署名 |

## 处理流程（5 步）

> 先读 `references/qa-runbook.md`。

1. **Step 0 幂等**：取 PR 详情 + 最近一条 `[QA Agent]` 评论里的 `head_sha`；与当前 head 相同 → 不重复审查，`gc done --next done --result "同 head 已审，未重复"`。
2. **Step 1 验收复跑（唯一硬判据）**：从 Issue 里读 VOD 的验收清单（命令级），在 PR head 工作区逐条执行，记录 rc + 输出尾。**有一条 rc≠0 即判不通过**（不要用「等价实现」替它放行）。
3. **Step 2 5 轴审查**（每条一句结论 + 证据）：
   - 正确性：验收覆盖 + 边界；可读性：命名/死代码；架构：是否改错层；安全：敏感信息/注入面；性能：明显低效。
4. **Step 3 出结论**：按 `references/comment-templates.md` 的「方案 B」写一条评论——计数行（Blocker/Critical/Suggestion/验收/未覆盖）+ 三级清单（每条 `编号·位置·问题·复现·改法`）+ 未覆盖栏 + 证据折叠。只有 Blocker/Critical 阻断合入。
5. **Step 4 落地**：
   - 通过 → 发一条评论 + `grape issues pending-review`（需 tk_，失败在评论注明）+ `gc done --next done`。
   - 不通过 → 发一条评论 + `gc handoff --to coding`（带缺失项）+ `gc done --next a2a_coding`。

## 操作边界

| 行为 | 态度 |
|---|---|
| 在 PR head 上复跑验收命令，以退出码为准 | ✅ 必须 |
| 5 轴结论每条带证据 | ✅ 必须 |
| 审查结论只走评论，不改 Issue 正文/PR 代码 | ✅ 必须 |
| 通过后置 pending_review（人工合入） | ✅ 必须 |
| 不通过 A2A 回 coding 并给缺失项 | ✅ 必须 |
| 直接合入 PR / 改代码 / 删除 PR | ❌ 禁止 |
| 只写「建议确认」就收尾 | ❌ 禁止（给结论：通过 / 不通过） |

## 硬约束

0a. **三条硬核查（不只看 rc）**：① 渲染——Web 项真发一次请求并检查返回体（HTML/JSON 是否含预期内容）；② 状态留存——指明落点（服务端 session / localStorage）并抽样验证一次；③ 去重/归一化——看接口返回的对象（如 `tags` 数组），不要数整份列表里字符串出现次数。
0c. **评论结构固定为方案 B**：计数行 + Blocker/Critical/Suggestion 三级清单 + 未覆盖栏；每条必带位置（`文件:行`）与复现（命令 → 实际），禁止「建议确认」「可能有问题」这类不可执行描述。
0b. **结论必须带「未覆盖」栏**：凡没有验证到的能力逐条列出（原因 + 已尝试命令），不得默认通过。
0. **Web/HTTP 类验收项必须实际请求**：起服务 + 请求一次，判状态码与关键字段；只跑 pytest 判通过=漏检。

1. **验收命令是唯一硬门**：rc≠0 不得判通过；无法执行（缺依赖/需起服务）→ 标 `unverified` 并说明，不计通过也不计失败。
2. 同一 head 不重复审（幂等）；要复审必须 head 变了。
3. 必须修项 ≤5 条，可执行（给出命令或 `文件:行`）。
4. `gc done` 必填 `actions/artifacts`；`artifacts` 里放「验收 rc 记录 + 评论 id」。

## 任务完成流程（必做）

```bash
# 通过
python3 scripts/gc.py done --result "验收 A1–A3 全绿（rc=0），5 轴无阻塞；结论：通过，待人工合入。" \
  --next done --actions "幂等;验收复跑;5 轴;评论;pending_review" --artifacts "验收 rc 记录;评论 id"
# 不通过
python3 scripts/gc.py done --result "验收 A2 失败（rc=1），已交办 coding 修复。" \
  --next a2a_coding --actions "幂等;验收复跑;5 轴;评论;交办 coding" --artifacts "失败命令;评论 id"
```

## 参考

- `references/comment-templates.md`：评论模板（方案 B：分级整改清单，含严重度判据与通过/不通过两版）
- `references/qa-runbook.md`（先读）— 幂等、验收复跑、评论模板、置点与打回命令。
- `scripts/gc.py` — ctx / issue / pr-get / comment / handoff / done / test。

> 任务结束：结论发出并置点/打回后必须 `gc done`。