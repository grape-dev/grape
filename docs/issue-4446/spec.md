# Spec: Issue #4446 — 跨 Issue 放行开关与拦截可观测性

> 目标开发分支：`arch-weekly-11-ljt`｜本文件为仓库内实现索引副本（Issue 已发布 Spec 评论）。

## Objective

让「发布前一致性断言」（Issue #2225）在父子 / 姊妹 / 关联单的正常协同写入下有一条**显式、
可审计**的放行通道，消除 `allow_cross_issue` 死代码；同时把 target / title / body / related
四类 409 文案分流，并补齐 `grape_release_guard_blocked_total{branch}` 指标与阈值告警，
结束「24h 526 次拦截、零告警、文案一律归因为并发串稿」。

## 现状（实测与代码证据）

| 事实 | 证据 |
|---|---|
| 守卫已声明覆盖语义，但 7 个调用点无一提传 | `src/api/git_repo_api.py` `_release_guard_reject(...)`；`release_guard.check_issue_consistency(allow_cross_issue=False)` |
| 请求体没有任何生产者 | `IssueUpdateBody` / `CommentBody` / `PRCreateBody` / `PRUpdateBody` 均无该字段 |
| 24h 拦截 526 次（target 53 次硬失败），无计数无告警 | 仅 `log.warning("release guard blocked ...")` 一行，四种因由混在一起 |
| target 分支被归因为「暂存被其他会话覆写」 | 与 title/anchor 共用同一措辞，误导排障方向 |

补充实测（本次运营中复现）：任务单**自身**回填正文（目标 = 任务 Issue）时，正文里引用了
其他单作锚点（如本单引用 `Issue #2225`），anchor 分支同样 409，合法元数据回填路径被阻断。

## Scope

### In Scope

1. 契约字段：`IssueUpdateBody` / `CommentBody` / `PRCreateBody` / `PRUpdateBody`（另含
   `IssueCreateBody`，令 7 个调用点全部可透传）新增 `allow_cross_issue: bool = False`。
2. 接线 7 个 `_release_guard_reject` 调用点（issues create/update、issues comment
   create/update、pulls create/update、pulls comment）。
3. 放行收敛：`flag=true` **且** 目标 Issue 在本仓存在（上游 GET 200）**且** token 为本仓
   会话 scope，三者齐备才放行；探测失败 fail-closed。
4. 审计：runtime 域表 `grape_t_release_guard_cross_issue_audit`
   （session_key / task_issue / target_issue / operation / repo_key / created_at）+
   INFO 日志；表不可写降级 WARNING，不阻断写入。
5. 文案分流：target / related 提示显式开关；title / anchor 保留原「疑似暂存…」措辞；
   409 detail 增加 `reason`(target/anchor/title/related) 与 `hint`。
6. 指标与告警：`src/kernel/release_guard_metrics.py` 提供
   `grape_release_guard_blocked_total{branch}`；15min 内 >20 次打 ERROR
   `RELEASE_GUARD_ALERT`（env `GRAPE_RELEASE_GUARD_ALERT_THRESHOLD`）。

### Out of Scope

- 父子 / 关联关系**自动**放行（免开关）——另开 Issue，待本开关上线后基于 `agent_tasks`
  与 issue 关系评估。
- grape-cli 仓 `--allow-cross-issue` 专属开关与详情参数——契约字段上线后另单跟进。
- 锚点判定规则本身（`Issue #4381` / `#4257` / `#4335` / `#4329` 引用误判族）。

## 关键设计决策

| 决策 | 选择 | 理由 |
|---|---|---|
| 放行形态 | 显式开关（非关系自动） | 可审计、零误放行 |
| 授权位置 | `release_guard.authorize_cross_issue` + API 层探测 | 断言保持库级「显式覆盖」原语，#2225 行为零回归；授权在闸里收敛 |
| 审计载体 | DB 表 + INFO 日志双写 | 追溯「谁在何时跨单写入」，单通道各有盲区 |
| 指标位置 | kernel 模块 + insight 注册 | 与 `comment_metrics` 同构，避免 kernel→domains 反向依赖（check-arch R1） |
| 探测失败 | fail-closed（409） | 无法核验目标单存在时宁可拒写，不跨单串稿 |

## Acceptance Criteria

- [x] `tk_` 会话对同仓子单发评论带 `allow_cross_issue=true` → 2xx 并落线上；不带 → 409。
- [x] `allow_cross_issue=true` 但目标 Issue 不存在 → 409，文案说明「在本仓不存在」。
- [x] `allow_cross_issue=true` 但 token scope 非本仓 → 409，文案说明会话作用域。
- [x] 探测异常 → 409 fail-closed（无线上写入）。
- [x] target 分支不再出现「暂存被其他会话覆写」并提示显式开关；anchor/title 保留原措辞；
      四类 detail 含 `reason`/`hint`。
- [x] 放行写入产生一条审计行 + 一条 INFO 日志；表不可写时写入仍成功并留 WARNING。
- [x] `/metrics` 可见 `grape_release_guard_blocked_total{branch=...}`；15min 超阈值打
      `RELEASE_GUARD_ALERT`。
- [x] 新增 `tests/runtime/test_issue_4446_release_guard_cross_issue.py`、
      `tests/kernel/test_issue_4446_release_guard_metrics.py`；既有 #2225 / #4257 / #3811
      用例全绿。