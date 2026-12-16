# Issue #7005 需求文档：场景未声明 work_branch 且未注入时不得静默回落仓库默认分支

## 背景
`src/domains/runtime/agents/executor.py` 的 `_apply_runtime_env_contract` Work Branch 一致性校验（#6419）第三支：`_declared_wb` 与 `_injected_wb` 双缺失时仅告警后放行，worktree 实际落到仓库默认分支，与 #6419「绝不静默回退仓库默认分支」不变量冲突（生产 4 条签名，含 coding/qa 任务）。

## 目标
1. 双缺失 + Issue 域任务：结构化留痕 `GRAPE_WORK_BRANCH_SOURCE=repo_default`（可追溯实际分支落点）；coding/qa 保留 WARNING（风险域），纯 vod/spec 等无基线域降级为 info（去噪）。
2. 场景注册期：场景含 coding/qa 节点而 advanced_options 无 work_branch → 注册期 WARNING（提示补配置，不阻断注册）。
3. 不回归 #6419 两支（已声明未注入补齐 / 声明不一致覆盖）行为。

## 验收（对齐 Issue）
- [ ] 双缺失 coding/qa：`GRAPE_WORK_BRANCH_SOURCE=repo_default` 落 env + WARNING。
- [ ] 双缺失 vod：info、无 WARNING 噪声；同样带结构化留痕。
- [ ] 注册期：含 coding/qa 节点且无 work_branch → WARNING；有 work_branch → 无告警。
- [ ] #6419 两支行为不变，且建立基线时清除回落标记。
