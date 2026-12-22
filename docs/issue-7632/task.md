# Issue #7632 任务分解

## 写侧语义

- [x] `add_managed_repo`：`webhook_id=None` 保留已存 hook id，`0` 仍是显式清空。
- [x] `add_managed_repo`：`dev_scene` / `bot_username` 同为 `None` 保留哨兵——未传时 UPDATE
      写回已存值（等价于不改），显式传值才覆盖。
- [x] `webhook_pending` 列 + 写读助手（未迁移库按「可作准」降级）。

## 归属回收

- [x] `clear_managed_repo_org_binding` 不再清 `webhook_id`，落 `webhook_pending` 待确认。

## 失败对账

- [x] `reconcile_after_host_failure`：`reused` / `missing` / `unknown` / `cooled` /
      `skipped_no_token` 五态，异常不外抛。
- [x] `find_webhook` 三态契约：命中=int、确认无=None、无法判定=抛错；真实 finder
      不再把 403/空列表/非列表/重试耗尽吞成 None，并补真实契约用例。
- [x] `_post_failure_reconcile` 包一层日志，接入 `host_repo`（GitHub 与通用）、
      `repair_host`（查询/复用 409/建 hook/无 id）与 `create_new_repo` 终态失败出口。

## 修复入口非 2xx

- [x] `_host_failure_status` / `_raise_host_failure`：429 / 403 / 409 / 502 分档，
      `detail` 保留既有字段并补 `code`/`error_code`。
- [x] `repair_host` 的查询失败、复用失败、建 hook 失败、无 hook id 兜底全部改走非 2xx。

## 组织仓放行

- [x] `_org_repo_admin_override`：读托管行 `org_id` 与当前用户角色，`owner`/`admin` 放行；
      `_host_owner_conflict` 与 `_require_repo_bot_token_owner` 接入，跨组织不放宽。

## 未注册平台

- [x] `host_repo` 保留调用方点名的 provider，平台卡目录未注册时 422 `PLATFORM_NOT_REGISTERED`。

## 复审修正（2026-12-21，第二轮）

- [x] **空列表=确认无**：三个 finder（repo_manager 通用/GitHub、vcs.base Generic）恢复
      空列表 → `None`；401/403、非列表、重试耗尽仍抛 `WebhookLookupUncertain`。
- [x] **归属接管三档（第五版）**：`_repo_takeover_override` 认①托管行 org_id、②`organization.org_repo_key`、
      ③该仓 VCS **admin/owner**（仓库管理员/组织所有者；比解除托管的 maintainer 阈值更严，不缓存）；`deny`/`unknown` 一律 403，
      请求体 org_id / namespace 不作证据；接管落 `repos_host_takeover` 审计 + 探测日志。
- [x] **①②有记录即 403、不探测**：已登记归属的组织不能被上游角色绕过（两条反例用例锁定）。
- [x] **第三档可回退**：`GRAPE_REPO_TAKEOVER_VCS_TIER`（默认 1），关闭即只保留①②；
      开关状态随接管审计落 `vcs_tier_enabled`。
- [x] **第三档作用域**：只到 `/host`、`/repair-host`；`bot-token` / `rebuild-webhook` /
      `generate-webhook-secret` 传 `allow_vcs_tier=False`。
- [x] **无主仓「认领」闸门（第六版，越权收口）**：托管人为空（未登记或历史路径 A 的
      `host_user_id=0/None`）时，`/host`、`repair-host`（含已注册行，复审 CS3-08）与写长期凭据的
      四个接口统一过 `_claim_allowed`：平台管理员 / 该仓已登记组织的 owner-admin 放行；**有登记
      归属但不是管理员或归属读不出 → 拒绝且不回落上游探测**（与接管共用 `_recorded_ownership`，
      复审 CS5-16）；只有真无主仓才用上游 admin/owner 判定，且同受 `GRAPE_REPO_TAKEOVER_VCS_TIER`
      控制（复审 CS8-05）；失败一律 `403 REPO_CLAIM_FORBIDDEN`。进程内装配路径（`request is None`）
      不受此闸。
- [x] **repair-host 归属闸门**：他人托管行上普通成员修复即夺权 → 现在同口径 403
      `REPO_HOSTED_BY_OTHER`（未注册/无托管人不拦，#671 自愈保持）。
- [x] **通道身份不再算管理员**：`tk_`/`api_key` 不再被当平台管理员
      （`_require_repo_bot_token_owner`、`repo_credential_guard`）；真管理员（`role=admin`
      令牌 / `is_platform_admin`）仍可。
- [x] **对账审计补全**：`unknown` / `skipped_no_token` 也落 `webhook.failure_reconcile`
      （复盘要能区分「上游确认无」与「压根没查成」）。
- [x] **撤回平台管理员接管（第三版更正，保留）**：`_host_owner_conflict` 删除
      role=admin / is_platform_admin / worker 分支，孤儿行改由第三档接管。
      注意口径区别：写长期凭据的 `_require_repo_bot_token_owner` **保留**真管理员
      （`role=admin` 令牌 / `is_platform_admin`），只删「通道身份即管理员」。`grape_accounts`
      没有 role 列，`is_platform_admin` 只由 `_resolve_user_or_platform_admin` 注入。
- [x] **pending 读侧补登记**：`insight/routes/dashboard.py::_check_host_status` 保留
      `webhook_pending` 及其诊断，不再按「webhook_id>0 即正常」清空。
- [x] **查询阶段错误分档**：host_repo 查 hooks 的 401/403/404/429 保留既有可操作文案/状态码，
      只有无法归类的查询失败回通用 502。
- [x] **unknown 也进冷却**：单令牌路径 `cool_unknown=True`；多令牌整轮结束后记一次。
- [x] **GitLab 占位行** `webhook_id=None`（重托管不清既有 id）。
- [x] **冷却表并发安全**：`_FAILURE_RECONCILE_AT` 读写/裁剪统一持 `threading.Lock`。
- [x] **对账审计实证**：`tests/mgmt/test_issue_7632_audit.py` 断言
      自域审计表有 `webhook.failure_reconcile` 行（该通道无 mgmt
      `EVENT_TYPES` 白名单；`log_audit` 白名单不作用于 insight 自域审计）。
- [ ] **本单不做（已登记，见 spec「本单不做」）**：验收 2 存量空壳行自动发现（探活仍
      `if not expected_wh: continue`）、验收 3 失败行写 org_id/is_org_repo、验收 4 的
      前置 hooks 权限校验与降级 bot 重试、验收 5 `上游有 hook + 库内 id=0` 自愈用例。

## 用例与文档

- [x] `tests/mgmt/test_issue_7632_host_failure_preserve.py`：保留哨兵、归属回收、对账三态；
      复审新增空列表/403 对账结论、unknown 冷却、看板保留 pending、组织放行四场景。
- [x] `tests/mgmt/test_issue_7632_hosting_guard.py`：修复失败非 2xx、未注册平台拒绝、
      纯 PAT 链路、复用上游 hook 的正向路径。
- [x] `tests/mgmt/test_issue_7632_zero_hook_scenarios.py`：零 hook 首次托管 200（基线对拍：
      base 200 / 首版分支 502）；查 hooks 403 → 403 + 可操作文案。
- [x] 既有用例随契约同步：`test_issue_2126_host_diagnostics.py`、`test_issue_6160_rate_limit_copy.py`
      的修复失败断言改为 `pytest.raises(HTTPException)` + `detail` 字段断言；
      `test_s62_repos_hosting_migration.py` 的 Generic finder 空列表断言改为 `None`；
      `test_org_provisioning.py` 的 fake host 按真实出口清 host_status；
      `test_repos_host_provider.py` 的 hooks fake 返回 `[]`。
- [x] `docs/issue-7632/{spec,plan,task}.md`。
- [ ] `standards_check.py` 无 `missing`。
- [ ] 提交 → 推送 `feat/issue-7632` → 建 PR（base=`arch-weekly-11-yaw`）→ Issue 评论 → A2A QA。
