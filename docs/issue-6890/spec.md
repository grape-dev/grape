# Spec: Issue #6890 — 任务事件变量注入缺口（部署业务变量、ORG_ID、模型 config）

> 评级：ready | 目标开发分支：weekly-mys | 仓库内实现索引副本（Issue 已发布 Spec 评论 210333507）。

## Objective
派发期变量注入清单化：场景/任务声明所需变量，平台在派发时统一「声明清单 → 注入 → 校验 → 审计」，
缺失项落任务快照并在任务详情显式提示，而不是让任务执行中途失败。

## Scope
### In Scope
1. 声明载体复用场景 `advanced_options.custom_fields`，增加声明项类型（deploy/org/model/runtime）；
   未显式声明时按变量名前缀推断，存量场景无需改写。
2. 部署业务变量 `DEPLOY_APP_NAME`/`ARTIFACT_SOURCE`/`GIT_REPO_URL`/`OUTPUT_DIR`/`DEPLOY_PATH`/
   `BUILD_COMMAND` 派发期派生；无法派生的落 `DEPLOY_ENV_MISSING=<names>`。
3. 组织上下文 `ORG_ID`/`GRAPE_ORG_ID`/`ORG_ISSUE_NUMBER` 成对注入：`ORG_ID` 缺失置 `ORG_ID_MISSING=1`，`ORG_ISSUE_NUMBER` 缺失单独置 `ORG_ISSUE_NUMBER_MISSING=1`。
4. 模型配置 `ai_models.image` 的 url/model/key 按声明组装并注入为 `AI_MODELS` JSON；未声明的组件不注入、不记缺失；值随加密快照下发、审计只记名字，任务详情/接管上下文读面按键名与 JSON 结构递归脱敏。
5. `GRAPE_PYTHON` 在**执行侧**（真正运行任务的主机）校验存在且可执行；不可用回退系统 `python3`，仍不可用置 `GRAPE_PYTHON_UNAVAILABLE=1`。派发主机与 worker/沙箱可能不同机，派发侧只下发候选路径。
6. 审计（仅变量名/状态，无值）落任务快照，任务详情接口与任务日志信息条（即任务详情落地面）展示缺失清单。

### Out of Scope
- 不放开 `GRAPE_*` 保留名前缀白名单。
- 不改各技能自身业务参数校验；不做部署流程编排改造。

## Acceptance Criteria
- [ ] 部署派发时六个业务变量按声明/仓库身份注入，缺项落 `DEPLOY_ENV_MISSING`；
- [ ] 组织场景 `ORG_ID` 与 `ORG_ISSUE_NUMBER` 成对注入，`ORG_ID` 缺失置 `ORG_ID_MISSING=1`，Issue 号缺失单独置 `ORG_ISSUE_NUMBER_MISSING=1`；
- [ ] 模型任务携带 `AI_MODELS`（`ai_models.image` 的 url/model/key），密钥仅按声明注入；任务详情/接管上下文不返回密钥明文；
- [ ] `GRAPE_PYTHON` 在执行主机校验可执行性，不可用回退或标记；
- [ ] 缺变量在任务详情显式展示；
- [ ] 未声明变量的场景/任务行为与现状一致（零回归）。