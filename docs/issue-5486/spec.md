# Spec: Issue #5486 — 组织场景技能包交付与发布前物化校验

## 目标

- 组织场景（`scene_type=org`）建需求不再因技能包不可物化被预检拦截；
- 技能缺口前移到发布阶段暴露，发布前置门禁默认阻断；
- `skill_unresolvable` 报错区分「平台缺包」与「用户配置」，平台缺包给出普通流水线替代路径；
- 未就绪组织场景在场景列表带 `ready=false` + 缺失清单，前端置灰不可选。

## 根因

`configs/pipelines.json` 的 `scenes.org` 引用 `org-intake-cli` / `org-dispatch-cli` /
`org-aggregate-cli`，三包已随仓库提交在 `.grape/skills/org/`，`_OFFICIAL_AGENT_TYPES`
也已含 `org`。缺陷实例是**发布产物未携带 org 三包**（`release_pack.pack_skills` 只打包
独立 grape-skills 仓库），运行实例技能目录停在旧快照；同时发布预检无技能物化门禁。

## 范围

- In：org 三包随 skills 子包发布；`scripts/deploy_preflight.py` 新增 pipelines.json
  全技能物化门禁（`--warn-only` 热修通道）；预检报错分层；场景列表 ready/缺失清单 + 前端置灰。
- Out：org 三包实现内容；`scenes.org` 节点编排/交接语义；存量失败单回补。

## 验收

1. 组织场景建单通过预检并可派发；
2. 被 pipelines.json 引用的技能不可物化时，发布预检报出场景/节点/技能/reason 且非零退出；
3. 报错区分平台缺包与用户配置，平台缺包含「普通流水线」替代路径；
4. 未就绪组织场景列表 `ready=false` 且前端不可选；
5. 普通流水线行为不变；
6. 现有测试通过，新增测试覆盖上述四点。