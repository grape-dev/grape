# Issue #5403 · git-repo 代理 owner 守卫按 bot 凭据账号消歧同名属主

> 基线：arch-weekly-11-yaw ｜ 类型：P1 缺陷修复 ｜ 上游：#4087（仅用户名等值判据）

## 问题
个人空间仓库属主（如 `gitcode:And-ZJ2/hello-blog80`）与平台登记的 bot 用户名同名时，
`validate_owner_repo` 仅按用户名小写等值比对，把真实属主误判为 bot：
`git-repo` 全组端点（repo/tree/contents/issues get/comments list/create）400 `REPO_OWNER_IS_BOT`。
带 `gitcode:` 前缀可绕过（因前缀未归一），要求调用方手工加前缀，与注入契约不一致。

## 目标
1. owner 守卫由「仅用户名等值」升级为「用户名 + bot 凭据账号事实」联合判定：仅可确认是 bot
   账号时才拒绝；同名普通账号放行；
2. owner 的 `provider:` 前缀在**校验与 repo_key 派生**两处都归一：裸 owner 与 `gitcode:<owner>`
   产出的 ident / repo_key 完全一致（不得出现 `gitcode:gitcode:<owner>/<repo>`）；
3. 保留 60s 进程内缓存与解析失败 fail-open（不误拦），但解析失败必须留可归因日志；
4. 真实 bot 仍 400；组织仓既有调用零回归。

## 方案
- `src/kernel/repo_key.py::validate_owner_repo`：先归一 provider 前缀；`bot_accounts`
  支持旧字符串与结构化记录 `{username,type,verified}`；结构化记录在 `verified=False`
  （登记名与 bot 凭据账号不同名 / 解析失败）或显式非 bot 类型时放行，其余拦截。
  判据不掺 owner 账号 id——出站路径取不到 owner 的账号事实，无调用方的参数一律删除。
- `src/api/git_repo_api.py`：`_repo_token` 用裸 owner 校验并拼 ident；repo_key 派生统一走
  `_repo_key_for`（先剥前缀再拼键），同源覆盖 `_capability_guard`（关联仓能力判定）、
  `_pr_origin_task`（出站台账 PR 归属/自合闸门）；`_bot_account_usernames` 在 owner 命中
  登记名时探测账号事实（`mgmt.public.get_global_bot_account_identity`），结果按
  (provider, username) 60s 缓存，失败缓存为空并 fail-open；未命中不探测。
- `src/domains/mgmt/public/__init__.py::get_global_bot_account_identity`：用平台全局 bot
  凭据 `GET /user` 核实登记名是否为凭据所属账号，输出 `{username,id,type,verified}`；
  登记名与凭据账号不同名时不回填对方账号 id；两处异常分支补 `log.debug`
  （只记 provider/username 与异常类型，不记 token）。

## 验收
- 裸 `--owner And-ZJ2` 与 `gitcode:And-ZJ2` 均通过 owner 校验，且 ident / repo_key 完全相等
  （无双重前缀，scope enforce 下同仓不被 403）；
- 真实 bot 仍 400 `REPO_OWNER_IS_BOT`；组织仓 `grape-dev` 零回归；
- 登记名与 bot 凭据账号不同名 / 显式普通账号放行；解析失败不误拦且留 `log.debug` 线索；
- 不桩 `_bot_account_usernames` 的真实解析链路有用例钉住（门面签名漂移即红）。