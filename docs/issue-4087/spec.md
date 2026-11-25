# Issue #4087 · 仓库身份单点解析与出站硬校验

> 基线：arch-weekly-11-ljt ｜ 类型：P2 缺陷修复 ｜ 关联：#3679(open)、#2935(closed 但现象复现)

## 问题
同一条 sre 任务里仓库身份被拼成两种互斥错值：
- REPO_OWNER 取到 bot 账号（grape_dev_bot）/ 触发人登录名 → GitCode `GET /repos/<owner>/<repo>/issues/63` 恒 404 `Project not found`；
- REPO_NAME 为空 → `POST /api/git-repo/<owner>//issues/63/comments` 双斜杠路径，落路由层恒 405。

根因：`direct_executor._execute_agent_inner` 保留 Issue #94 遗留的
`split_owner_repo(exec_account or repository)` 覆盖块，把触发人账号当 owner、repo 段留空，
覆盖了 #1660 已统一的 `derive_repo_identity(repository, repo_key)` 正确派生。

## 目标
1. 仓库身份单点解析：REPO_OWNER/REPO_NAME 只由 REPO_FULL_NAME（缺失回退 repo_key）派生，禁止从会话/用户/bot 字段回退拼装；
2. 出站前硬校验 owner/repo 非空且不含 `/`，畸形 400 + `INVALID_REPO_FULL_NAME`；
3. 账号名与 owner 区分：owner 命中 bot 账号 → 400 + `REPO_OWNER_IS_BOT`；
4. GitCode「Project not found」404 短熔断 + 结构化告警，任务终态可见 `repo_identity_source`（invoked/fallback）；
5. 建树前 `git worktree prune`；`already exists` 走既定降级（本分支 #3482 已实现），不再 refuse degrade。

## 验收
- 三种畸形输入（owner=bot、repo 空、owner=用户登录名）被回归覆盖；
- 404/405 清零（畸形路径出站前 400 拦截）；
- API 链路与 worktree 链路同一 owner/repo。
