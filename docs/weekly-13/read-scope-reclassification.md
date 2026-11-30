# 只读端点 token 作用域改判（read-scope）

日期：2026-11-30
状态：已实现（分支 `fix/read-only-token-scope`，基线 `origin/weekly-13`）

## 问题

Agent 任务日志里，多个仓库、多个角色的任务在数天内反复命中同一条 403：

```
Session token not allowed on this endpoint (account/platform management)
```

一部分任务最终失败，其余多以"降级/换路/写无法完成报告"收尾（跑完了但活没干）。命中命令集中在只读调用：
`scenes list`、`scenes with-pipeline`、`scenes market`、`skills search`、`skills download`、
`skills stats`、`skills featured`、`skills files/sub`，另有直接 `curl` 打 `/api/scenes*`、
`/api/skills*`、`/api/feedback/*`、`/api/runtime/*/tasks` 的。

## 根因

不是某条指令写错，是两次改动叠加：

1. `3e44f242b9`（2026-09-15，batch A）：为了让 skills/scenes 端点进对外契约
   （`route_is_public` 只收录挂了"对外认证依赖"的路由），把 `skills.py` 11 处 + `scenes.py` 24 处
   `get_current_user` 批量换成 `require_no_session_token`，**作用域被"进契约"顺手收紧成 user_only**。
2. `fa36143482`（2026-09-22，Issue #219）：按"agent 只要 `GRAPE_SCENE_ID`，不需要场景清单"的假设，
   把 `GET /api/scenes` 明确判为 user_only。

该假设被真实任务推翻：跨仓 vod、PR 订阅、场景交接目标核对都需要列场景/技能；
`require_no_session_token` 还带一条指向死路的提示（"use GRAPE_API_TOKEN"），agent 照做后
`GRAPE_SESSION_TOKEN` 仍优先 → 同一事件反复撞 3~5 次。

要点：**dual 依赖 `get_current_user_or_api_key` 同样在 `_PUBLIC_AUTH_DEPS` 里**，
改回 dual 不会让端点掉出对外契约（`x-token-scope` 自动变 `dual`，CLI 在 WORKER 模式自动可见）。

## 改判清单

只读 → dual（17 个）：

- skills：`skills_search`、`skills_stats`、`skills_agent_stats`、`skills_featured`、
  `skills_categories`、`skills_tag_suggest`、`skills_download`
- scenes：`scenes_list`、`scenes_with_pipeline`、`scenes_market_list`、`scenes_market_categories`、
  `scenes_market_detail`、`scenes_market_applied`、`scenes_market_experience_check`、
  `scenes_tag_suggest`、`scenes_engine_status`、`scenes_skills_for_agent`

保持 user_only（写/账户/凭据/组织/管理台）：skills upload 之后的 update/delete/convert/
patch_meta/like/comment-create；scenes create/update/delete/apply/copy/pin、advanced-options
写/reveal、branches 写、deploy-url 写；以及所有 credentials/api-keys/oauth/org/admin/bot-token 读。

## 安全边界：改判不等于给 tk_ 跨仓能力

- `skills_download`：`repo` 缺省时取会话绑定的 `repo_key`（旧行为是空 repo 放行**全部** repo 范围技能包），
  显式传别的仓 → 403 `REPO_OUT_OF_SESSION_SCOPE`；会话没有绑定仓库又显式传 `repo` → 同样 403（fail-closed）。
- `_resolve_scene_repo_key`（scenes 读端点统一入口）：显式 `repo` 与 token 绑定仓库不一致 → 403 同码；
  缺省仍回落 `token.repo_key`（Issue #534 的语义不变）。
- `scenes_market_detail`：`repos`（哪些仓库在用该模板）对 tk_ 只回自己 `accessible` 的条目——
  跨租户仓库名单不是 agent 排障所需。
- **所有 dual 场景读端点统一走 `_resolve_scene_repo_key`**：market 列表、market applied、
  skills-for-agent、experience-check、skill-scope-audit 之前各自调 `_resolve_repo_key` 或回落
  恒返回 None 的 `app_current_repo()`，改判后会留下跨仓读缺口 + 本仓技能不可见；现已逐一对齐。
- **repo 域收窄只认能力位**：`tk_` 与接管 `tko_` 都是 repo 作用域会话（`auth_caps.REPO_SESSION`），
  收窄统一走 `bound_repo_key(user)`，不再用 `is_worker_session`（AGENT_SELF）或 `auth_type` 字面量，
  否则 `tko_` 会整体漏掉绑定仓库校验。
- **无前缀 `repo` 按 token 的 provider 归一**（`repo_key.bare_matches`）：绑定 `github:o/r` 的会话传
  `repo=o/r` 不会被 `to_repo_key` 的 gitcode 默认前缀误判成越权；scenes 读端点、`skills_download`、
  `skill-scope-audit` 三处共用同一判定。
- `deps.py` 的 403 构造统一用 `USER_SCOPE_MESSAGE`；runtime 角色标签依赖的导入已补到模块级，
  避免会话 token 命中时 `NameError` 退化成 500。
- `engine-status` 不再把越权 403 吞成 2xx `degraded`；`experience-check` 对会话体检**绑定仓库**，
  而不是拿模板默认仓名去解析（否则 agent 恒被判越权）。

## 403 文案

`auth_caps.USER_SCOPE_MESSAGE` 改为可执行版本：说明 tk_ 缺 `user_scope`、
**只设 `GRAPE_API_TOKEN` 无效**（WORKER/ALL 下 session token 优先）、唯一出口是
`GRAPE_CLI_MODE=USER` + `GRAPE_API_TOKEN` 或 Web JWT；响应体补 `error_code=CAPABILITY_REQUIRED`、
`capability`、`auth_type`（便于日志聚合）。

## 防回归

`tests/kernel/test_read_scope_allowlist.py`：

- 任何 GET 端点若被标 `user_only` 必须登记在 `FROZEN`（含理由分组），否则测试失败；
- `FROZEN` 里条目消失/改判也会失败（防清单腐烂）；
- 17 个改判端点必须保持 `dual` 且仍在对外契约里；
- 会话 token 跨仓取场景 → 403。

`tests/kernel/test_token_scope_guard.py` 的 `TestScenesScope` 同步改判：
scenes list/with-pipeline/market 对 tk_ 放行，写接口仍 403。

## 验证：虚拟 token 端到端，不需要灰度

不需要灰度发真流量。测试里用平台自己的签发函数（`issue_session_token`）真签一枚 `tk_` 落到
test DB，请求走 `get_current_user_or_api_key → auth_caps → 路由`，与 worker 里完全同一条链，
只差生产库里的业务数据。实测（虚拟 token，repo_key=`gitcode:grape-dev/grape`）：

```
200 /api/scenes                  {"scenes":[],"total":0}
200 /api/scenes/with-pipeline    {"scenes":[],"total":0}
200 /api/scenes/market           {"scenes":[{...}]}
200 /api/skills/search?q=vod     {"skills":[]}
200 /api/skills/stats            {"stats":{"0":{"scene_count":9,...}}}
200 /api/scenes/skill-scope-audit
403 POST /api/scenes             （写接口仍 user_only）
403 GET /api/scenes?repo=other/repo  REPO_OUT_OF_SESSION_SCOPE
```

对应测试：`test_virtual_session_token_end_to_end`（断言 200 / 写 403 / 跨仓 403）。

关于「老 token 无 provider 前缀」的担心：现网会话 token 的 `repo_key` 全量核对均为
`<provider>:<owner>/<repo>` 形式，且签发链 `issue_and_inject_session_token` 传入的就是 canonical
`repo_key`。所以不需要为兼容老格式放宽比较，直接复用 kernel 既有的 `same_repo_key`
（provider 前缀大小写不敏感、跨平台同名仓区分）。

```
python3 -m pytest tests/kernel/test_read_scope_allowlist.py tests/kernel/test_token_scope_guard.py
python3 -m pytest tests/api/test_openapi.py        # 仅剩基线既有失败 tasks_preflight
```

`tests/api/test_openapi.py::test_public_ops_have_operation_id_summary_security` 与
`tests/api/test_api_docs_sync.py` 的 4 条失败在 `origin/weekly-13` 上同样失败（无 tasks_preflight
登记 / org_repos_branch_update 缺文档），与本改动无关。

## 后续（本次不做）

1. 第二批只读：`runtime_tasks_list`、`runtime_credential_tasks`、`runtime_cloud_sandboxes`、
   `settings_sandbox_*`、`sandbox_audit_*`、`task_logs_*` —— SRE 排障需要，但贴平台资产/凭据台账，
   需逐条确认返回体无明文后再放。
2. CLI：`grape_cli/registry.py` 的 `_UNLOCK_HINTS["user_only"]`（"set GRAPE_CLI_MODE=ALL to use"）
   与 403 追加语（"use GRAPE_API_TOKEN / Web JWT"）仍然误导，需随 worker wheel 升级修掉；
   建议加"环境里有 tk_ 且未显式 --token 时，设 ALL 也直接本地报错"的闸。
3. 技能命令参考表：补 `dual / user_only / session_only` 列（当前写"只读"且未标 scope）。
4. `docs/weekly-03/token-scope-classification-design.md` 里"scenes 不归 D 类，否则破坏 VOD 技能"
   与后续 batch A 的 24 处全转 user_only 自相矛盾，需在下一轮文档整理时对齐。