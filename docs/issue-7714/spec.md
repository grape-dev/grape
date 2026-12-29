# Spec: Issue #7714 — issue 接收查重 + coding 建 PR 基线校验 + dashboard dev_scene 读写一致性

Target branch: `weekly-mys`

## Objective
把三类平台侧缺陷收敛为确定性前置门禁：重复/同源来单在接收环节并入既有 open issue；
coding 建 PR 的 base 必须等于所属场景 `work_branch`；dashboard `dev_scene` 读侧与
`PUT default-scene` 写侧同源一致。

## Scope
### In Scope
1. 接收查重：`issue_intake` 模块按标题归一化（NFKC + 小写 + 去空白/标点）与关联反馈号/需求号
   匹配既有 open issue，命中则并入既有单并回写合并说明评论，不新建 Issue。
2. 过程单挂靠：监控/过程类单据（如「PR 失败排查」「告警跟进」）识别目标 PR/任务单，
   写入 parent 关联；目标 PR 到达 merged/closed 终态时自动收尾关闭过程单。
3. 建 PR 基线校验：仅关联本任务 Issue 的 worker 会话生效；取 Issue 场景快照
   `work_branch`，为空回落仓库默认/智能推荐 fallback；base 不匹配返回 409
   `PR_BASE_WORK_BRANCH_MISMATCH`，发版场景可显式 `allow_base_override=true`。
4. dashboard 一致性：`GET /api/dashboard/{owner}/{repo}` 的 `dev_scene` 读取真实生效
   默认（仓库默认场景，为空取 recommend fallback），以 `dev_scene_source` 标明来源。

### Out of Scope
- 存量重复单/废 PR 批量治理；智能推荐与场景配置管理。

## Acceptance Criteria
- [ ] 「同题第二单」（标题归一化或关联反馈/需求号命中）并入既有 open issue，不新建。
- [ ] 「PR 失败跟进单」挂靠目标单，目标 PR merged/closed 后自动收尾关闭。
- [ ] 场景 `work_branch=X` 时 coding 以 `Y(≠X)` 为 base 建 PR 被拒绝并报错；base=X 正常。
- [ ] `PUT default-scene` 后立即 `GET /api/dashboard/{owner}/{repo}`，`dev_scene` 一致。
- [ ] 现有测试通过，新增测试覆盖以上场景。