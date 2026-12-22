# Spec — Issue #6853：跨仓内容任务的目标内容仓进入凭据作用域

> 目标分支：`weekly-mys`。需求与 Spec 来自 Issue #6853（comment id=210253896 的任务拆解）。

## 背景
Issue 派发在任务仓（如 PracticeHub），改动目标却是另一个内容仓
（如 `Lingxi-HandsOn/practices-codearts-docs`）。会话 git 凭据只覆盖 Issue
归属仓，内容仓未声明为实现仓库/场景关联仓库时 `repos git credential` 返回
403「仓库不在授权范围」，交付降级为补丁 + 人工接力。

## 目标
派发时从 Issue 上下文（正文显式声明、A2A carried_context、场景配置）解析目标
内容仓，产出「实现仓库集合」= 任务仓 ∪ 目标内容仓；换券作用域与 worktree
落点都按该集合生成。未声明时回退单仓，行为与现状一致。

## 范围
- WP1 派发时解析目标内容仓：场景 `target_repo` > A2A `carried_context` >
  Issue 正文显式字段（`目标仓库：owner/repo` / `target_repo: owner/repo`）> 宿主仓。
- WP2 换券 scope 按实现仓库集合生成：`_session_scene_linked_repo_keys` 的成员
  即授权集合，403 只对既不在集合内也未单独授权的仓库返回。
- WP3 内容类任务落点：集合内目标仓带 `target=true` 并入 `GRAPE_LINKED_REPOS`
  并注入 `GRAPE_TARGET_REPO*`，coding 在目标仓建树/推送/建 PR，任务仓仅承载 Issue。
- WP4 scope 可审计：签发与拒绝日志、403 诊断记录成员与来源、签发时点。
- WP5 设备运行时侧注入非阻塞：解析失败显式降级，不阻断派发。

## 安全边界（正文为外部可控输入）
Issue 正文可被任务仓内任一可发 Issue 者编辑，故正文声明的目标仓不能无条件并入
换券授权面（否则可把 bot 凭据作用域扩到任意「bot 有凭据」的仓，以 bot 身份
clone/push）。正文声明仅在下列信任边界内生效：
- 与宿主仓同 provider 且同 org（同一信任边界；跨平台同名 owner 不等于同一凭据主体）；
- 或运营在 `GRAPE_ISSUE_TARGET_ALLOWED_ORGS`（逗号分隔 `owner` / `provider:owner`，
  `*` 表示显式接受全量风险）中登记；默认空（CS8-08 整改：预置由部署配置下发，
示例配置含内容仓 org `gitcode:Lingxi-HandsOn`），
  使跨 org 内容任务在默认部署即可用（`runtime-config.json` `issue_target.allowed_orgs`
  可覆盖）。
边界外一律忽略并打降级标记 `issue_body_repo_untrusted`（回退宿主仓，不放宽授权）。
A2A `carried_context` 与场景配置是平台/运营侧可信来源，不受此限。
无场景会话不解析上下文目标仓（无场景即无其来源），避免认证热路径为无关会话同步
读 Issue 正文；场景内正文读取失败进短 TTL 负缓存，热路径不重复付费。

## 非目标
- 不按散文里的仓库提及猜测目标仓（避免平台级 Issue 被误判成内容任务）。
- 不放宽授权：集合外的仓库仍 403；正文声明的跨 org 目标仓需显式登记才入集合。
- 不把正文读取失败静默当成「无声明」：失败与无声明在降级标记上区分。

## 验收
- 跨仓内容任务声明目标内容仓后，会话可对目标仓 clone/push，无需补丁接力。
- 未在授权集合内的内容仓仍返回 403「仓库不在授权范围」。
- 换券 scope 成员与来源可在日志/403 诊断中追溯。
- 未声明目标仓的任务行为不变（回退宿主仓）。
