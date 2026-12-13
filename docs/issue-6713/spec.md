# Issue #6713 需求文档（Spec v3）

## 目标

在 #5237 多仓凭据基础上补齐两件事：

1. 前端用统一「项目/组织 → 仓库多选」选择器替换自由文本，默认仓库显式可选；
2. `scope=repo` 的 worker 可在 owner 有权限的多个仓库复用，允许跨项目/跨组织。

## 需求模型

- `scope=repo` = owner 的 worker + owner 有权限（已加入且已托管）的仓库集合；**不要求同项目/同组织**。
- 使用：`credential.scope=='repo'` 且仓库 ∈ 绑定集合且调用者是该仓成员时可用；每个绑定仓成员均可用；未绑定仓/非该仓成员不可见、不可用。
- `scope=user` 仍 owner-only，不共享。
- `grape_t_runtime_credential_repos` 是 repo scope 唯一授权源；`repo_key/owner_id` 仅兼容单值（默认仓、引擎注册、旧 SQL 兜底、UI 展示），不参与 eligibility。
- `credential.org_id` 仅兼容/展示，取默认仓所属组织（个人空间/未归属为 `''`），**不得作为授权或派发来源**。
- 个人视图只是选择入口之一，不做特殊限制；不要求只绑个人仓。

## 功能需求

- `GET /api/settings/runtime-credentials/repo-options` 返回当前用户已加入的全部托管仓库，按各仓所属组织跨项目分组（个人空间按 `org_id=''` 归组），含 `bound` 标注；`org_id/project_id` 仅作视图过滤。
- 创建、scope 切换、卡片全量替换绑定三个写入口统一校验：仓库在调用方可见集合且已托管；403 仅保留「调用方对该仓无权限」「仓库不在 managed_repos」。
- `repo_filter` 读路径先校验调用方成员资格（非成员凭 `repo=` 不可见）。
- SQL 可见性 `repo_key/owner_id` 分支只认 `scope='repo'`，防历史行残值泄露。
- 绑定集合与主仓的标识是 `repo_key`（含平台前缀）：写入、读口、选择器同格式；同名仓跨平台
  并存时不得退化为裸名（裸名会被解析到默认平台的同名仓）。
- 主仓库显式化：`primary_repo_key` 优先，未传则保留原主仓，否则按 `repo_key` 排序取首个；主仓只作默认仓（引擎注册/兼容），不具授权含义；主仓变更同步引擎注册行。
- 存量单仓凭据无感迁移。

## 验收

- 一台 worker 绑 A/B 两仓（可不同项目），A 仓成员与 B 仓成员各跑一条任务均成功；
- C 仓成员不可见、不可用；
- 非成员即使带 `repo` 参数也看不到绑定仓凭据/引擎；
- `scope=user` 凭据仅 owner 可见。

## 范围外

彻底移除 global、单凭据仓库数量上限、前端整体改版。