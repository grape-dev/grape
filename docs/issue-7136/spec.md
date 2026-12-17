# Issue #7136 · owner 守卫按账号归属判定 bot（不以用户名等值）

> 基线：arch-weekly-11-yaw（快照 `5c0b2a1cfa57`）｜ 类型：P1 回归缺陷 ｜ 上游：#4087 / #5403

## 问题
`gitcode:And-ZJ2/hello-blog80` 的真实属主 `And-ZJ2` 被 owner 守卫判成 bot 账号，
`git-repo` 全组端点（repo / tree / contents / issues get / comments list / comments create）
返回 400 `REPO_OWNER_IS_BOT`；同 owner 的 `issues detail` 正常，说明只有代理守卫被判错。

## 为什么 #5403 之后仍然复现
平台 bot 的用户名在保存 bot token 时由 `/user` 派生命名（`config_store.py` 写
`bot_username = login`），因此「登记 bot 名 == bot 凭据 login」在结构上是**恒真**的条件，
不含任何 bot 事实。守卫把这条恒真等值当作「确认这是 bot 账号」的判据：
只要属主名与被设为平台 bot 的那个账号同名（个人 PAT 被配成平台 bot token 时必然同名），
真实属主必被拒。判据里缺的是**账号归属**：owner 段指向的账号，究竟是不是本仓的属主账号。

## 目标
1. bot 判定改为账号归属：owner 账号 id 与登记 bot 账号 id 一致**且**该账号名下不是本仓时才拒绝；
   名字巧合同名不再构成拒绝理由。
2. owner 是仓库真实属主（仓库元数据可读到、其 `owner.id` 即 owner 段账号）→ 放行，
   即使该账号同时被登记为平台 bot（个人 PAT 被当 bot token 的常见配置）。
3. 账号事实不可得（无 bot 凭据 / 无 token / 上游异常）→ fail-open 放行并留 `log.debug` 归因，
   不得回落到名字等值拦截。
4. `--owner <provider>:<owner>` 与裸 owner 同口径（沿用 #5403 的前缀归一）。
5. 仍拒绝时 400 文案给出可执行合规写法（provider 前缀、`REPO_FULL_NAME` 派生、平台 bot 配置项）。
6. 真实 bot 账号（owner 段指向 bot 账号且该账号名下无此仓）仍 400，安全边界不放松。

## 判据（事实来源，不看名字）
- **bot 侧**：平台全局 bot 凭据 `GET /user` → `{id, type}`；`type` 只取平台上报值，不再合成。
- **owner 侧**：`GET /repos/{owner}/{repo}` → `owner.id`（GitLab 为 `namespace.id`）；仓库不可见
  （干净 404）时回落 `GET /users/{owner}` → `{id, type}`。
- 决策：`owns_repo=True` → 放行；`owns_repo=False` 且两侧账号 id 相等 → 400；
  其余（id 不等 / 任一侧事实缺失 / 上游异常）→ 放行。
- `type` 与 `verified` 都不参与判定：gitcode/gitlab 对普通账号与 bot 凭据账号同样上报
  非 bot 类型，`verified` 只是「登记名 == 凭据 login」而该等值恒真；把任一当放行口，
  真 bot 就永不被拦，把任一当拦截依据，同名属主必被误杀。

## 待决策数值
| 数值 | 当前暂定 | 缺哪种测量 | 登记 |
|---|---|---|---|
| `GRAPE_OWNER_FACT_NEGATIVE_TTL_S`（负证据 / 不可判定档缓存 TTL） | `10s`（env 可覆盖） | 负证据命中率 + 陈旧容忍度，用于定上界 | 代码侧标 `<undecided>`（`src/api/git_repo_api.py` 常量注释）。实测（2026-12-17，四主控现有 nginx 日志窗口）：共 108,802 次 `/api/git-repo` 请求，owner 命中登记 bot 名 0 次（174: 17,597 / 79: 36,217 / 189: 29,489 / 108: 25,499），负证据路径未在生产触发——命中面近零，10s 可先保留；窗口约一至两天，只覆盖走 mgmt 代理的请求 |
| owner 事实探测时延与 bot 凭据配额 | 稳态 1–2 次串行 GET，冷缓存最坏 3 次（含凭据身份 `GET /user`）；单次 5s 超时 | 生产 P95 时延 / 命中率 / 配额消耗 | 实测（同日，同凭据）：`GET /repos/{owner}/{repo}` 273–281ms、`GET /users/{owner}` 126ms（各 3 次）；冷缓存最坏约 0.7s，相对 5s 超时有约 7 倍余量，正证据 60s / 负证据 10s 缓存下稳态每 (owner, repo) 60s 一次 |

## 验收标准
- [x] 登记名与 bot 凭据 login 同名、但 owner 是仓库真实属主 → 放行（不再产出 `type=bot/verified=true` 的合成事实）
- [x] 同名陌生人（owner 账号 id ≠ 登记 bot 账号 id）→ 放行
- [x] 真 bot（owner 段为 bot 账号且该账号名下无此仓）→ 400 `REPO_OWNER_IS_BOT`
- [x] 真 bot 以生产形态（登记记录 `type` 取平台上报的 `User`）→ 仍 400（请求链路不落到 424）
- [x] 账号事实不可得 → fail-open，日志可归因（provider/owner/异常类型，不记 token）
- [x] `gitcode:<owner>` 与裸 owner 落到同一 ident / repo_key / 同一判据
- [x] 400 文案给出可执行写法
- [ ] 生产部署实例实测（`--owner And-ZJ2 --repo hello-blog80` 全 2xx）——发布后由 SRE/QA 复核