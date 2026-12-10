# Issue #4430 Spec：git-credential 的 one-shot / TTL 契约与实测对齐

> 目标分支：`arch-weekly-11-yaw`（跨流水线基线，Issue #1753）
> 需求来源：Issue #4430 最新 `[Issue Agent] 📋 Spec Document`（comment 207879394）

## 目标
`GET /api/repos/{owner}/{repo}/git-credential` 自述「one-shot / short-lived,
TTL」，但真机复验暴露两处不一致：

1. 换券后 +631.8s（超过 `expires_in=600`）复用同一张券 push 仍 rc=0，远端 ref
   前进——`expires_in` 只在响应字段层声明，未落到鉴权校验层；
2. 同一会话连续两次换券返回完全相同券值，不满足一次性语义。

本 Issue 让契约与实测一致：可强制的地方（本服务 Git 代理鉴权层）真正强制 TTL
与新券；不可强制的地方（客户直连上游 GitCode）如实描述，不再宣称已成事实。

## 关键事实（决定方案边界）
- 默认路径返回的是**上游平台 token 本身**（仓库 bot PAT / 用户 PAT）。git 客户端
  （`grape git`，见 grape-cli `commands/git.py`）只从响应取 `username/password`
  注入 `http.extraheader`，**不使用 `clone_url`**，直接对 `gitcode.com` 鉴权。
- 上游 GitCode 对 PAT 的过期判定不受本仓控制；本仓无权让一个长期 PAT 在 600s 后
  失效。因此「超 TTL 被鉴权层拒绝」只能在**本仓可控的鉴权入口**（`/api/git-proxy`）
  上实现。
- 本仓已有 Git 代理（`src/api/git_proxy.py`）与会话 token TTL 体系，可复用其鉴权
  与上游 token 现解析链路。

## 范围
### In Scope
- 端点契约文案与响应字段如实化：默认模式明确 `one_shot=false` /
  `ttl_enforced=false`，`expires_in` 标注为客户端刷新提示。
- 新增 `one_shot=true` 模式：每次换券签发新的随机 `gcred_` 券，落库仅 sha256；
  券只对签发时的仓库有效，由 `/api/git-proxy` 在鉴权层校验 TTL 与仓库绑定，
  超时/跨仓在到达上游前被拒绝（401/403，零远端写入）。
- 代理侧 `gcred_` 鉴权：以 grant 行身份现解析上游 token（平台 token 不落第二份
  明文、不回客户端）。
- 回归：TTL 内正常 push/fetch、既有 tk_/tko_ 代理链路与直连凭据链路不回归。

### Out of Scope
- CLI 端命令行为改造（`grape-cli` 仅调用方）；不改 `grape git` 的凭据注入方式。
- 其它凭据类型（长期 PAT / bot token）生命周期策略。
- 强制所有调用方走代理（会直接破坏现有 `grape git` 直连链路）。

## 验收标准
- [x] `one_shot=true` 连续两次换券券值不同（sha256 不一致）。
- [x] `one_shot=true` 超 `expires_in` 的券经代理 push/fetch 被 401
      `GIT_CREDENTIAL_EXPIRED` 拒绝，且不产生上游请求（零远端写入）。
- [x] `gcred_` 券跨仓库使用被 403 `GIT_CREDENTIAL_REPO_MISMATCH` 拒绝。
- [x] TTL 内 `gcred_` 券经代理正常转发；既有 tk_/tko_ 代理用例仍绿。
- [x] 默认模式契约如实：summary/description/响应字段不再宣称强制 TTL；
      `expires_in` 明确为刷新提示。降级依据为需求 Expected behavior 3。
- [x] 现有相关测试通过；新增用例覆盖签发/过期/仓库绑定/代理转发/两种契约。

## 风险与缓解
| 风险 | 影响 | 缓解 |
|------|------|------|
| 默认模式仍返回上游 PAT（无法在服务端强制其过期） | 中 | 契约与响应字段如实标注；需要强保证的调用方使用 `one_shot=true` + 代理 |
| 启用 one_shot 需 `GRAPE_GIT_PROXY_BASE` 且使用 clone_url | 中 | 未配置/无会话身份时显式 503/400，不静默退回长期凭据 |
| gcred_ 行与 tk_ 共用 session_api_tokens | 低 | 独立 kind + 独立 session_key 命名空间，不参与 tk_ 轮换/续期；TTL 到期由既有 purge 清理 |

## 设计决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 一次性语义 | A 每次新券 / B 同券二次拒绝 | A | 一次 push 会发 info/refs + receive-pack 多个请求；严格「用一次即废」会打断正常 push。A 满足「每次换券新值」，TTL 单独强制 |
| TTL 校验位置 | 签发层 / 鉴权层 | 鉴权层（Git 代理） | 签发层无法拦截后续直连上游的 git 操作 |
| 默认模式 | 强制代理 / 如实降级 | 如实降级 + 可选 one_shot | 强制代理会使现有 `grape git`（忽略 clone_url）全面失败 |
| 券状态存储 | 内存 / DB | DB（`session_api_tokens`, kind=`git_credential`） | 跨进程、多副本代理均能校验；复用既有 purge |