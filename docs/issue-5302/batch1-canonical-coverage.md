# Issue #5302 批次 1：canonical 出口与守卫读侧

目标分支 `dev`。批次 1 与批次 5 已合并为同一个 PR #2854（分支 `feat/issue-5302-fc`）；
原批次 1 的独立 PR #2793（目标分支 `weekly-mys`）已关闭、被 #2854 取代——按文档复跑时不要再用
#2793 的分支或基线。本批只做「读对字段、配置生效」，不改判定语义（切换前 shadow compare）。

## 改动

- **D1**：平台卡新增五个声明位 `webhook_action_map` / `webhook_body_paths` /
  `webhook_content_key_paths` / `webhook_redact_keys` / `webhook_object_family_paths`；
  Builder 校验值域（未知事件类型整卡拒绝），四张卡各跑 `get_platform_card()` 自检。
  注：`webhook_redact_keys` 本批只做声明位与落库（模型/DDL/卡），**消费点由 C2 批次接线**；
  接线前它不产生脱敏效果，运维不要依赖该声明判断「已脱敏」。
- **D2**：`vcs/canonical.py` 统一产出 `canonical_event` / `canonical_action` /
  `canonical_content_key` / `canonical_body` / `canonical_object_family`；四个归一化入口
  都经同一出口写 `_raw_action`。A1–A5 的方言/对象族/正文/写侧改动由卡数据 + canonical 出口承接。
- **D3**：正文/marker 守卫读 `canonical_body`；内容键读 `canonical_content_key`；
  `resolve_issue_id` 读 `canonical_object_family`（PR 讨论不取 PR 号）；规则动作读
  `canonical_action`；内部同步触发按平台卡构造载荷与事件头（source=provider）。
- **D3a（判定语义零差异）**：canonical 只在规则表能区分时才改写动词，基线「无规则命中
  → 放行」的形态一律保留原动词，保证切换前后 L1 判定差异为 0：
  - `PR_OPENED`: 保留 `reopen`（GitCode/GitLab；GitHub 发 `reopened` 走 open）；
  - `PR_UPDATED`: 保留 `edited`（GitHub 元数据编辑，折叠成 `update` 会落进
    `no_commit_on_pr_update` 门 → 基线放行变 skip）；
  - `PR_REVIEW`: 保留 `submitted`/`created`/`dismissed`/`edited`（GitHub review 载荷，
    折叠成 `review` 会命中默认规则 `(pull_request_review, review)=0`）；GitCode 的
    `review`/`approve` 仍按规则表拒绝；
  - `PR_UPDATED` 的 `synchronize`（GitHub 真推新提交）**不**保留原动词：它折叠成
    `update` 是想要的 canonical 语义，`pr_update_triggers_subscription` 读 GitHub
    顶层 `before`/`after`（不等=有新提交）放回主路由，避免复审被误杀。
  判定语义若要进一步收紧（例如 GitHub 元数据编辑也过滤），应作为独立改动，先跑
  shadow compare 再交维护者拍板，不随本批静默生效。
  统一生效（判定结果变化、方向是「规则终于管到 GitHub」，属设计目标而非回退）：
  GitHub 首版因动词不匹配对所有事件都是 `no_rule`（规则表完全没生效），归一后
  `opened/labeled → open`、`closed+merged → merge`、`update/synchronize → update`
  都按规则表求值；`pull_request_closed`（未合并且未合并的关闭）按
  `(pull_request_closed, close)=0` 跳过，与 GitCode 同口径。如需保留基线的
  「关闭也放行」，应改规则表（allow=1），不改代码。
- **E7**：`_platform_bot_row` / `get_global_bot_usernames` 改用 `get_domain_engine("mgmt")`，
  事件域读平台行不再 1146；60s 缓存内两个名单函数均可见。

## 验收断言覆盖（批次 1）

| 断言 | 本批状态 | 落点 |
|---|---|---|
| 1 | 已覆盖 | Gitee 动词/merge、GitHub `issue.pull_request`→`note_hook_pr`（canonical 出口） |
| 3 | 已覆盖（读侧） | `canonical_body` 回退链被台账/marker 守卫读取 |
| 4 | 已覆盖 | GitHub PR 讨论 `note_hook_pr`，issue_id 不取 PR 号 |
| 7 | 已覆盖 | 四平台同一动作 canonical 字段逐字段相等（测试锁定） |
| 10 | 已覆盖 | `_raw_action` 由 canonical 出口单点写出 |
| 11 | 已覆盖 | `canonical_content_key` = 评论 id；同仓 Issue 评论回归 |
| 13 | 已覆盖（source） | 内部触发按平台卡构造，source=provider |
| 14 | 本文件 | 覆盖率自查 |
| 20 | 已覆盖 | 平台行经域感知引擎可读，两名单函数均可见 |

批次 2-4（动作词表全量规则翻译、E1/E2、E3-E5/C2）不在本批。
