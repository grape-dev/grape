---
name: proj-qa
version: 0.1.29
description: |
  Acceptance station of the meta scene. Statically check the built scene (nodes, handoff, skill
  resolvability), run the requirement's end-to-end cases (default 3, pattern decided per requirement),
  verify goal consistency and real artifacts (no hallucination), confirm feedback can flow back, then
  hand off to proj-sre or reject back to proj-coding.
  Use when: a new or changed scene must be accepted before publish (场景验收、端到端验证、qa).
tools:
  - grape
  - bash
---

# 场景验收（proj-qa）

输入：proj-plan + 仓内 `scene.json` + **预演场景证据 `.scene-build/preview.json`**（coding 建）+ PR/分支。输出：`qa-verdict/v1`（分项判定）+ 证据，PASS 交 proj-sre，REJECT 回 proj-coding（≤2 次）。

**验收分层（硬口径）**：本站在场景发布**之前**，正式场景（`{name}`）此时不存在——「正式场景已建 / `resolvable` / 入口 `deploy url` / 推荐规则命中 / PR 订阅已开」一律记 `deferred(post_publish)` 交 sre 回验，**不得写成 qa 的 blocker**。qa 只判两件事：① 仓内产物正确（`scene.json` / payload / 技能包与 head 一致）；② 在 **preview 实例**上 E2E 跑得通。

**仓库资产模式（平台变量缺失时的合法形态）**：如果 VOD/plan 已声明「本场景未配置平台变量，本次只输出仓库资产」，那么没有预演实例、没有正式场景都是**预期**，按 `deferred(post_publish)` 记，不判 REJECT；此时验收只判仓库资产（`scene.json` + payload + 技能包 + PR）与静态/交棒结论。拿「正式场景还没建」判 REJECT 会让「qa 拒 → coding 重做 → 场景仍不存在」空转。

## 一、安全硬约束

1. 只读校验为主：不修代码、不改场景、不配规则；缺陷修复一律回 coding。
2. 平台操作走 `grape`，**禁止 curl / python 直连平台 API**，包内脚本也不例外（只许 `subprocess` 调 `grape … --json-out`）。
3. 403/401 按既有口径：403 说明需管理员/维护者权限，401 只说凭据失效，都不换 token、不绕行。
4. token 不打印、不落盘；`GRAPE_API_TOKEN` 只由 CLI 从环境变量读，命令行不传 `--token`。
5. **不改写 Issue 正文与原始描述**：verdict、blocker 清单、证据一律发评论；Issue 原文只读。

## 二、环境变量

`REPO_FULL_NAME/OWNER/NAME`、`ISSUE_NUMBER`、`ACCOUNT`、`GRAPE_SCENE_ID`、`TOKEN`（用户级 API Key 的注入载体，旧场景用 `VODTOKEN` 兜底；`GRAPE_` 是平台保留前缀，变量名不能写 `GRAPE_API_TOKEN`）、`GRAPE_API_TOKEN`（CLI 读取名，由技能桥接；`--token` 一律不传）。

## 三、前置检查

**先做凭据桥接**：`[ -z "${GRAPE_API_TOKEN:-}" ] && [ -n "${TOKEN:-}${VODTOKEN:-}" ] && export GRAPE_API_TOKEN="${TOKEN:-$VODTOKEN}"`（平台保留 `GRAPE_*` 前缀，注入载体统一 `TOKEN`，旧场景 `VODTOKEN` 兜底；不 echo、不落盘）。

**再校验环境变量非空**：对 `REPO_FULL_NAME`/`REPO_OWNER`/`REPO_NAME`/`ISSUE_NUMBER`/`ACCOUNT`/`GRAPE_SCENE_ID`/`GRAPE_API_TOKEN` 逐个跑 `[ -n "$V" ] && echo "$NAME=ok" || echo "$NAME=missing"`（只打变量名与 ok/missing，**绝不打印值**）；任一 missing → STOP 回帖列缺失项，不带着空值继续。

再 `grape --version` ≥0.3.4 → `grape refresh` → `grape tasks current --json-out` + `grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out` + `grape issues pipeline --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out` + 读 plan/requirement；缺 → STOP 回帖。

## 四、五步校验

1. **静态**：`python scripts/check_scene_json.py scenes/{name}/scene.json` → 0 finding；`python scripts/check_preview.py --preview .scene-build/preview.json --repo "$REPO_FULL_NAME"` → 退出 0（schema/ready/e2e_ready/scene_id/节点 resolvable 全由脚本判，缺 `preview.json` = coding 没交付预演实例 → REJECT）。
2. **交棒 + 节点核验**：next 闭合、末站 complete、无环；每站 `handoff=a2a` 的目标在本场景存在；**用 `preview.json` 的 `scene_id`** 跑 `grape scenes detail --scene_id {preview_id} --repo "$REPO_FULL_NAME" --json-out`，每节点 `resolvable=true` 且 `scope_check.ok=true`（与 preview.json 记录比对，防编造）；`grape scenes engine status --scene_id {preview_id} --repo "$REPO_FULL_NAME" --json-out` 正常。**正式场景的 `scenes detail` 这一步不做**——发布后才存在，记 `deferred(post_publish)` 交 sre。
   **交办目标单独核验（J3b）**：交办前再跑 `grape scenes detail --scene_id "$GRAPE_SCENE_ID" --repo "$REPO_FULL_NAME" --json-out`，确认目标站（`sre`；REJECT 时是 `coding`）`resolvable=true` 且 `scope_check.ok=true`——preview 合规不等于下游可执行，两者分开验、分开留证。
3. **端到端（默认 3 个用例，套路按需求定，跑在 preview 实例上）**：用 `grape issues create --json`（`scene_id` = `preview.json` 的 id）造真实任务 → 轮询 `grape issues pipeline --number N --json-out` → 读产物与评论。用例由 requirement 的验收条款推导，不套模板。**不得用正式场景名造单**（它还不存在）；也不得自建第二个测试场景来顶替 preview。
4. **修复差分 + 根因回读 + 反幻觉**：声称修复类 PR 必跑 `python scripts/check_differential.py`，按 D1–D3 出两段证据：D1 base/head 各跑一次仓内 checker（base_exit≠0 且 head_exit=0 → discriminative；否则 non_discriminative；超时/无法执行 → deferred）；D2 夹具须有判别力，non_discriminative 直接 REJECT；D3 在被审 head sha 树上回读声称的根因路径/关键词，命中 0 → claim_unresolved REJECT。随后逐条对照 requirement 的 a–g；只认回读（scenes detail / skills detail / deploy url / PR 号 / 文件存在），不认“agent 说已完成”。
5. **feedback 回流**：确认 skill 内有 feedback 步骤；人为触发一次可复现失败（或读历史 feedback Issue），验证本仓生成 `[call_feedback]` Issue 且含场景+skill+现象。

## 五、verdict 契约（qa-verdict/v1）

评论里给**人类可读结论表**（检查项 / 结论 / 证据一句话），机读 JSON 放隐藏块 `<!-- qa-verdict` 换行 JSON 换行 `-->`；禁止 ```json 代码块。

```json
{"schema":"qa-verdict/v1","scene":"{name}","requirement_ref":"#12","result":"PASS|REJECT|CONDITIONAL",
 "checks":[{"id":"S1","name":"静态","pass":true,"evidence":"check_scene_json findings=0"},
  {"id":"D1","name":"修复差分","pass":true,"evidence":"base_exit=1,head_exit=0"},
  {"id":"D2","name":"判别力","pass":true,"evidence":"observation_sha 两段不同"},
  {"id":"D3","name":"根因回读","pass":true,"evidence":"build_news_report.py:123"}],
 "deliverables":[{"id":"A","pass":true,"evidence":"PR #5 + 文件"}],
 "e2e":[{"case":"主路径","issue":7,"pipeline":"completed","pass":true}],
 "goal_gaps":[],"feedback":{"verified":true,"issue":0},"blockers":[],"notes":[],
 "deferred":[{"id":"F1","why":"正式场景/入口/推荐规则/PR 订阅要发布后才有","owner":"sre","recheck":"scenes detail + deploy url get + config get"}]}
```

规则：任一 blocker → REJECT；仅 deferred（无法自动回验）→ CONDITIONAL 并写明；多交付项必须分项判定，禁止一个总 PASS。**发布后才成立的条款只能进 `deferred[]`（带 owner=sre 与 recheck 命令），不得进 `blockers[]`**；把「正式场景未建」写进 blockers 一律视为判定口径错误。声称修复类 PR 的 D1/D2 未出两段证据、或 D2 判 non_discriminative、或 D3 判 claim_unresolved → REJECT，不得以 head 单向 findings=0 放行；非修复类 PR 记 D1–D3 N/A 并写明依据。

**强制校验**：发 verdict 前先跑 `python scripts/check_verdict.py --requirement {req_json} --verdict {verdict_json}`：
- `verdict.deliverables[]` 必须逐项覆盖 `requirement.deliverables[]`（缺项 → 退出 1）；
- 总 `result` 取最差项（任一交付项 false 时不得 PASS）；
- 退出 0 才可发 verdict。

**feedback 归因**：失败反馈或 defer 必须带 `deliverable_id`；无法区分交付项时不判 PASS。

## 五.5 轮次硬限（REJECT ≤2）

- 判 REJECT 后、交办 coding 前**必须**跑：`python scripts/check_rounds.py --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --limit 2`。
- 退出 3（已达 2 轮）→ **不再交办 coding**：写 `[call_feedback]`，评论「已 N 轮 REJECT，请人工决定：继续 / 换方案 / 叫停」，`next_step` 用 `reply_comment`（人工待决不占 A2A 信号）。
- 第 3 轮起禁止自动返工；等人放行后才可继续。

## 六、流程

⓪ **先发接单评论**（防 no_progress 被杀）：`[QA Agent] 已接单：静态 → 交棒 → E2E×3 → 目标一致 → feedback`，之后再开始校验。
① 静态 → ② 交棒 → ③ E2E ×3（单例 ≤6 分钟，超时记 `deferred`，不阻塞其余）→ ④ 目标一致+反幻觉 → ⑤ feedback → ⑥ 出分项 verdict 并跑 `scripts/check_verdict.py` 退出 0 → **评论过 `scripts/check_comment.py` 到 findings=0** → 发 verdict 评论 → ⑦ PASS 先核验 `sre` 节点（`scenes detail` 的 `resolvable`/`scope_check` 双真）再交办 proj-sre；REJECT 先写 `[call_feedback]`（见下节）再回 proj-coding（带 blocker 清单与 deliverable_id，≤2 轮）→ ⑧ **Agent feedback 审视（必做、提交可选）**：`grape tasks complete` 之前审视一次本轮是否遇 CLI/技能体验问题；**仅在有明确可执行建议时**按 `references/feedback-review.md` 上报（无建议不调用；每任务 ≤2 条、429 即停、失败静默、不阻断收尾），结论写进 `actions`（`Agent feedback 审视：{无建议 / 已提交 #xxx}`）；环境级 403 且有建议时另记 `feedback-submitted:env-scope` → ⑨ `grape tasks complete --json '{"result_text":"verdict PASS","actions":[…],"conclusion":"…","artifacts":["qa-verdict 评论"],"issue_summary":"…","next_step":"a2a_sre","verdict":"pass"}'`（`next_step` 合法值只有 空串 / `done` / `reply_comment` / `a2a_{agent}` / `cross_scene_handoff` / `a2a_need_clarify` / `wait_for_dispatch`；人工待决用 `reply_comment`，不要自造 `pending_review`；QA 节点必须显式传 `verdict`，REJECT 分支传 `fail` 并按需带 `blocked_reason`/`resume_entry`）。

**时限硬约束**：整站 ≤20 分钟。到点先出 `CONDITIONAL` verdict（写明未完成项），不许静默长跑；轮询间隔 ≤60 秒，每次轮询不超过 12 次。
## 失败反馈 / Agent feedback 审视（硬）

- **审视必做、提交可选**（`references/feedback-review.md`）：`grape tasks complete` 之前审视一次本轮 CLI/技能体验问题，只在有明确可执行建议时 `grape feedback submit` 上报（无建议不调用；`description` 带齐 `source_agent`、`skill`、`location`（file:line）、`repro`、`expected`、`actual` 六字段；每任务 ≤2 条、429 即停、失败静默），`actions` 记 `Agent feedback 审视：{无建议 / 已提交 #xxx}`；环境级 403 有建议时另记 `feedback-submitted:env-scope`。它与下面的 `[call_feedback]` 单是两条通道：本节只收平台 / CLI / 技能体验，产物缺陷走 `[call_feedback]`。
- 出现 **REJECT**、任何 blocker、或 skill 自身缺陷（非客户需求问题）→ **必须建 `[call_feedback]` 单**，不允许只发评论：
  ```bash
  python scripts/report_feedback.py --scene "{场景名}" --skill proj-qa \
    --severity {blocking|severe|stability|authenticity} \
    --phenomenon "…" --expected "…" --actual "…" --repo "$REPO_FULL_NAME"
  ```
- 只报四类（阻塞/严重/稳定性/真实性）；建议级、披露级不写；同一问题（标题前缀）自动查重，不重复开单。
- 标签「场景自进化」由脚本补；session 凭据不足时正文已注明 `标签：场景自进化`（label_pending）。
- 正常 PASS 且无异常 → 不写。
## 人工审核点 / 评论规范（硬）

- 人工审核点：三种语义（`awaiting_input` / `pending_review` / `review-pass`）、`scripts/park_for_review.py` 落地命令、本站审核点表与「先评论→再置状态→回读」顺序见 `references/review-gate.md`。停住等人，不自行放行。
- 评论：洁净度、证据写法、隐藏机读块与「发前 `scripts/check_comment.py` findings=0」见 `references/comment-spec.md`。

## 参考文件

| 文件 | 用途 |
|---|---|
| `references/e2e-cases.md` | 用例设计法、证据清单、反幻觉清单（先读） |
| `scripts/check_scene_json.py` | scene.json 静态校验（与 coding 共用同一份） |
| `scripts/check_preview.py` | 预演实例证据校验（schema/ready/e2e_ready/scene_id/节点 resolvable），E2E 前必跑 |
| `scripts/check_verdict.py` | 分项覆盖 + 总结果取最差项（仅标准库，含 fixtures） |
| `scripts/check_differential.py` | 修复差分/判别力/根因路径回读（退出码 0/3/5/6/2） |
| `references/differential.md` | D1–D3 判定口径与 deferred 边界 |
| `references/review-gate.md` | 人工审核点三种语义、落地命令、本站审核点表、停住顺序 |
| `references/comment-spec.md` | 评论洁净度、证据写法、隐藏机读块与发前自检 |
| `references/failure-table.md` | 故障决策表（preview/正式场景 404 的分流与时限） |
| `tests/fixtures/diff/` | 三态差分 fixture + case_pr33 反例 |
| `scripts/report_feedback.py` | REJECT/blocker 时建 `[call_feedback]` 单（查重 + 标签） |
| `scripts/check_rounds.py` | REJECT 轮次统计；≥2 轮返回 3，禁止自动返工 |
| `scripts/park_for_review.py` | 人工审核点：置 awaiting_input / pending_review 并回读状态（站内 tk_ 走语义接口，只有 API Key 时回落 `issues status`） |
| `references/feedback-review.md` | Agent feedback 审视：审视口径、提交模板、克制与 actions 写法（收尾前必读） |
