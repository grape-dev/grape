# Issue #5374 需求文档（Spec）

> 目标合入分支：`dev`（基线 `b26ff1f9a4`）| 评级：P1 缺陷 | 来源：Issue Agent Spec（评论 id=206463847）+ 复审收口（第 2/3 轮）

## 1. 问题

GitHub 仓反复托管后，**库内验签密钥新、VCS 侧 hook 旧**，GitHub 侧真实投递全量 403，
外部仓建 issue 无任何反应。四条根因（main 分支逐行核对）：

| # | 根因 | 位置 |
|---|---|---|
| 1 | 读路径优先级把「仓库级凭据（用户 OAuth token）」放在随机密钥之前，密钥被完全遮蔽 | `src/domains/contracts/local/mgmt_local.py:145-150` |
| 2 | 通用复用分支按 `_use_path_b` 判定，GitHub 走 owner 模式却不删旧、不重建，却在写库时写入新 secret → 库/VCS 错位且「已托管」幂等返回，不自愈 | `src/domains/mgmt/routes/repos.py:2687` |
| 3 | 建 hook 缺 secret 时回落到调用方 token（token 即密钥），密钥随 OAuth 刷新失效 | `src/domains/mgmt/user/repo_manager.py:1609-1613` |
| 4 | `setup_webhook_kwargs` 第三参语义混用（GitHub owner 模式下发 `{}` → 回落 token），是 token-as-secret 的第二入口 | `repo_manager.py:1427-1435`、`repos.py:2714` |
| 5 | 全局换发 bot token 时用新 token 当 hook 密钥（GitHub 被重建成 token-as-secret，库内仍是随机 secret → 切读后 403） | `src/domains/mgmt/admin/config_store.py:778` |
| 6 | 存量对齐只认 `host_user_id` → bot token；GitHub branch 写 `host_user_id=0`，admin token 拿不到 → 整批 `webhook_pending` 不收敛 | `repos.py:2486`、`webhook_alignment.py:111` |
| 7 | path A 仓残留 `webhook_secret`：切读后 secret 优先 → 改用旧随机值验签，且 align/reconcile 都不覆盖 path A | `mgmt_local.py:153`、`webhook_alignment.py:174`、`:405` |

## 2. 目标

1. 验签密钥收敛为 `managed_repos.webhook_secret` 单一事实源（读路径 secret 优先）。
2. 四个托管入口（`host_repo` 通用分支 / `create_new_repo` 内联托管 / GitHub 专线 / `repair_host`）
   共用一套「复用 or 删旧重建」判定，重复托管不再产生「库新 VCS 旧」。
3. 新密钥**只在 create / rebuild 生成**，`reuse` 原样沿用 → 连续 3 次托管 = 1 个密钥 + 1 条 hook。
4. 删旧失败保持 loud fail：不写新 secret、不写 token、返回结构化失败。
5. 不新增 provider 分支（按平台卡 `webhook_dialect` / `webhook_path_b` 分派）。
6. **存量可恢复**：对齐任务的令牌候选覆盖「托管人 → 平台 webhook 列 → rc webhook → bot」，
   GitHub 无托管人的仓也能用历史 admin token 重建；候选逐个尝试，失败逐个换下一个。
7. **切读安全**：path A 残留 secret 自动清理（只清 secret、不动 hook），**清理失败必须
   loud fail**（库内仍按 stale secret 验签 = 继续 403，不得返回「已托管」）；平台 webhook
   列读回先解密（写侧是 N3 密文），解不开回落 `rc`；读路径在 secret 命中而旧优先级会取到
   不同值时打一条双读分歧日志（只记来源，不记值）。
8. **换发同源**：全局换发在 `github_web` 方言上用随机密钥并落库，token 只用于鉴权。
9. **复用自愈**：库内有密钥的复用分支做一次 ping 校验，**只认本次探测产生的投递**
   （历史 ping 的 2xx 不算健康）；最新一条非 2xx 才删旧重建一次，仍失败 loud fail
   （不返回「已托管」假成功）；读不到本次投递 → 保留 hook。
10. **纯复用不取令牌**：`remove_args` 惰性求值，缺所有者令牌不再 400。
11. **失败不丢状态**：owner 模式重建失败保留库内 `webhook_id`（对齐任务按 `webhook_id>0` 筛选）。
12. **跨域只走内部接口（A11）**：拒绝台账读下沉 insight 域并经 public 转发，mgmt 域不得
    `cursor_for("insight")` 直读他域表；读失败不得吞成空列表（对账空转必须可见）。
13. **新增后台特性可观测（A13）**：对齐/对账结果（aligned/pending/rebuilt/cleared/failed/cooled）
    进 kernel 指标收集器（未装 prometheus 时 no-op）；ping 成功/不可用路径均留日志。
14. **非查询写操作落审计（C3）**：`webhook.align` / `webhook.rebuild` / `webhook.stale_clear`
    经 insight 域审计原语留痕（只记 repo_key/提供者/hook id/令牌来源枚举，不落密钥值）。

## 3. 范围

### In Scope

- `repo_manager.resolve_webhook_reuse` 公共判定 helper（S1/B 档）。
- 四个入口改调 helper；`setup_webhook_kwargs` 第三参统一为 `owner_webhook` 语义（S1/B 档）。
- `setup_github_webhook` 去掉「token 当密钥」缺省（S2/C 档）。
- `get_repo_webhook_config` 读优先级 + `webhook_secret_source` 可观测（S3/A 档 + D 档）。
- 存量对齐任务、拒绝台账对账任务、`repair_host` ping 校验（S4）。

### Out of Scope

- GitCode 2,515 条残留旧 hook 清理（根因不同，单列跟进）。
- #4241 URL 漂移判定、#5302 事件词表/bot 身份、#4974 私有仓预检、#5193 a2a 托管校验口径。
- 前端展示与托管交互改版。

## 4. 决策（定案，不再征询）

| 决策 | 选择 | 理由 |
|---|---|---|
| 70 个无 secret 的 GitHub 仓 | 回填 + 重建（逐仓失败隔离） | token 随刷新漂移，保留回退只是延迟故障 |
| 密钥轮换触发条件 | 仅三种：无同 URL hook / owner 模式库内无 secret / 显式 rotate | 与「复用时禁止轮换」自洽 |
| repair 一致性校验 | ping（`github_web`）+ 全 provider 对账兜底 | VCS 不回读 secret |
| 读回退顺序 | `webhook_secret` > rc（仓库级 webhook 凭据）> 平台 webhook 列 | rc 存会变的用户 OAuth token；平台列在 S82 后已冻结、只作末位存量兼容 |
| 删旧失败 | `action=error`，不写 secret/token，结构化失败 | 静默复用 = 继续全量 403 |

## 5. 验收

- [ ] 同一 GitHub 托管仓连续 3 次托管：库内 `webhook_secret` 不变、hook 数不增、投递 200。
- [ ] rc 凭据与 `webhook_secret` 置不同值：验签取 `webhook_secret`（四 provider 参数化）。
- [ ] OAuth token 轮换/重新授权后投递仍 200（`setup_github_webhook` 无 secret 抛错用例）。
- [ ] 四平台回归：GitCode/Gitee/GitLab 托管仓投递成功率不变，无新增 `mismatch`；
      矩阵覆盖「rc 与 secret 不同值」「仅 rc」「仅列」「皆无」。
- [ ] 对账任务 24h 内密钥类拒绝收敛为 0（可重放、单仓失败不阻塞）。
- [ ] `repair_host` 对「库有 secret 但 VCS 值不同」的仓：ping 失败触发一次重建后成功。
- [ ] 现有用例回归：`test_github_webhook_owner_token.py`、`test_webhook_path_b_decision.py`、
      `test_issue_4241_webhook_state.py`、`test_repos_no_platform_branch.py`。
- [ ] 令牌候选：`host_user_id` 为空的 GitHub 仓，平台列/rc 里的历史 admin token 能驱动重建（S1）。
- [ ] 候选重试：第一个候选 404 时换下一个候选成功；全部失败记 `webhook_pending` 且不写密钥（S2/S3）。
- [ ] path A 残留 secret 一轮清空（S4），清后 `get_repo_webhook_config` 不再命中 secret。
- [ ] 全局换发：GitHub 走随机密钥并落库、GitCode 仍 token（S5）。
- [ ] 复用自愈：ping 失败重建一次后投递恢复；重建失败返回 `WEBHOOK_MISMATCH`（S6）。
- [ ] 纯复用缺 owner token 不再 400（S7）。
- [ ] owner 模式重建失败后 `webhook_id` 不被清零（S8）。
- [ ] 跨域读走 `insight.public`：台账读失败时 summary 里出现 error，而不是空结果（S11）。
- [ ] 对齐成功/重建成功同时产生指标计数与审计行（S9），审计 detail 中无密钥（用例断言）。
- [ ] host_repo 的 GitHub 复用分支：常量导入齐全 + 接自愈 helper（S10）。
- [ ] 复用自愈只认「本次 ping 事件」的投递结果：历史 push/issues 的 2xx 不得当成本次
      校验通过；没有 ping 投递 → `unavailable`（保留 hook，不重建）。
- [ ] `grape_webhook_alignment_total` 在 `install(registry)` 后可被 `collect()` 看到，
      且 `record_alignment` 使其 +1（S11）。
- [ ] 上游 hook 已被删除（DELETE 404）按幂等成功处理，对齐继续建新（S12）。
- [ ] 对账重建与对齐同样按候选令牌重试（S13）。
- [ ] `repair_host` 的破坏性决策只用三态 `probe`（unavailable 保留 hook，不重建）（S14）。
- [ ] 两个存量扫描函数不得在 `db_lock` 内 `fetchall`（分页 fetchone，锁外处理），
      `check_async_blocking` 相对 dev 零增量。
- [ ] rc `webhook` 行候选必须解密后再当令牌（N3），并有「候选值已解密」用例。
- [ ] `webhook_pending` 且 `webhook_id=0` 的仓下一轮仍被对齐选中（CS3-08）。