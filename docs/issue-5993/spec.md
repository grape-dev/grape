# Issue #5993 Spec（开发落地版）

## 目标
把「多 VCS 平台通用写法」从文档约束升级为可执行门禁，并收敛存量平台分支与两平台限制。

## 范围与落地
- A 档：新增 `src/domains/mgmt/vcs/capabilities.py` 能力探针；gitcode/github/gitee/gitlab
  四个适配器补 `fetch_archive(owner, repo, branch, token)`，gitee/gitlab 显式 `unsupported`；
  `source_consistency.py` 的来源校验由 provider 白名单改为能力位判定。
- B 档：新增 `tests/mgmt/test_provider_neutral_callsites.py` 与单调递减基线
  `tests/mgmt/provider_neutral_baseline.json`；按「能力位 / 适配器」分批下沉，首批把
  `source_consistency`、权限探针、默认分支与 token 登录状态收进适配器。
- C 档：新增 `scripts/check_change_size.py`、`scripts/check_metric_collectable.py`，
  扩展 `scripts/check-secrets.py` 扫 SQL 字面量中的 token/secret；均先以告警模式接入。
- D 档：场景 416（用户管理域专用开发流水线）coding/qa 换绑 `coding-cli-1`/`qa-cli`
  属平台配置，记录在 `docs/issue-5993/scene-416-rebind.md`，由场景管理员执行。

## 不做
- 不补 gitee/gitlab 实际归档下载实现（只显式 unsupported）。
- 不改权限三态语义（unknown 不删凭据）。
- 不把 VCS 适配层已有平台差异搬回调用方。
