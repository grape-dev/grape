# Issue #7455 任务拆解

- [x] R1 消费方审计（askpass / 沙箱 git / CLI / 其他工具），结论写入 Spec 与 PR 描述
- [x] 新增 `GRAPE_VCS_TOKEN_MODE=legacy|dual|short` 解析与一次性 WARNING
- [x] `_build_acp_envs` 三态转发逻辑，`short` 无任何长期 VCS token
- [x] 短时 `gcred_` 券 TTL 上限 900s、任务结束失效、不可续期、401/403 语义复核
- [x] 新增按通道区分的 401/403 计数指标并接入 git_proxy / git-credential / repogit
- [x] 新增三态、凭据生命周期与指标回归用例
- [ ] 灰度上线：legacy → dual 观察期（计数对比）→ short（见 `docs/security/vcs-token-short-mode-rollout.md`）
