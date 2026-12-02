# Issue #5302 批次 1：canonical 出口与守卫读侧

目标分支 `weekly-mys`。本批只做「读对字段、配置生效」，不改判定语义（切换前 shadow compare）。

## 改动

- **D1**：平台卡新增五个声明位 `webhook_action_map` / `webhook_body_paths` /
  `webhook_content_key_paths` / `webhook_redact_keys` / `webhook_object_family_paths`；
  Builder 校验值域（未知事件类型整卡拒绝），四张卡各跑 `get_platform_card()` 自检。
- **D2**：`vcs/canonical.py` 统一产出 `canonical_event` / `canonical_action` /
  `canonical_content_key` / `canonical_body` / `canonical_object_family`；四个归一化入口
  都经同一出口写 `_raw_action`。A1–A5 的方言/对象族/正文/写侧改动由卡数据 + canonical 出口承接。
- **D3**：正文/marker 守卫读 `canonical_body`；内容键读 `canonical_content_key`；
  `resolve_issue_id` 读 `canonical_object_family`（PR 讨论不取 PR 号）；规则动作读
  `canonical_action`；内部同步触发按平台卡构造载荷与事件头（source=provider）。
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
