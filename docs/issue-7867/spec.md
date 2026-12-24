# Spec — Issue #7867 VCS 仓库角色 authz 同步触发面与对账

## Objective
复用 `src/domains/authz/vcs_role_sync.py` 的 VCS 角色快照收敛语义，补齐同步触发面、周期对账与 enforce 可观测门禁，使 enforce 模式下仓库级写权限与上游 VCS 角色一致。

## Scope
- A 触发面：webhook 成员变更、org-bind/transfer 扩全量相关用户、登录/OAuth 去抖回填、手工刷新端点与页面入口（审计留痕）。
- B 周期对账：候选集 `user_repos ∪ managed_repos.host_user_id ∪ 已有仓库级绑定主体`，dry-run 差异报告与幂等 apply，记录 last_run 指标。
- C 可观测与门禁：覆盖率、待同步候选数、unknown 比例、最近对账时间/结果，阈值或失败告警时阻止切 enforce。
- D 语义约束：manual > legacy link-org > sync；unknown 保留；denied 撤 sync；缺凭据/上游失败 → unknown；不动 org scope；请求链路不实时调 VCS API。

## Acceptance
- 协作者新增/降级/移除经 webhook 异步收敛为 `granted_by='vcs-role-sync'` 的 `repo-*` 绑定；
- 新登录/OAuth 绑定后异步回填托管仓仓库级绑定；
- 手工刷新可用、本人可刷自己、管理面可刷指定用户、有审计；
- 定时对账 dry-run 输出差异报告，apply 二次幂等（add=0/remove=0），6 种状态语义正确；
- 覆盖率/最近对账指标可查，失败或超阈值告警并阻挡 enforce；
- 请求内无同步 VCS 网络调用；角色映射覆盖 admin/owner/maintainer/developer/read/none。
