# Issue #5374 方案设计（Plan）

## 1. 方案总览

新增 `repo_manager.resolve_webhook_reuse()` 作为**唯一**「复用 or 删旧重建」判定实现，
四个托管入口只调用它；读路径改为 secret 优先并输出来源；存量按「写库对齐 → 双读校验 →
切读 → 清理 rc 冗余行」灰度收敛。

```
repos.py: host_repo(通用) / create_new_repo / host_repo(GitHub 专线) / repair_host
                     │
                     ▼
repo_manager.resolve_webhook_reuse(hcfg, repo_key, existing_id, owner_webhook,
                                    stored_secret=..., remove_args=(token, owner, repo))
                     │  {"action": create|reuse|rebuild|error, "secret": <str>, ...}
                     ▼
   create  → setup_webhook(secret)                ; 新密钥（仅 owner 模式生成）
   rebuild → remove_webhook → setup_webhook(secret) ; 新密钥、hook id 归零
   reuse   → 原样沿用库内 secret（owner）/ 方言 token（路径 A），绝不轮换
   error   → 不写 secret / 不写 token，结构化失败（loud fail）
```

## 2. 决策表（helper 唯一实现）

| 条件 | action | secret |
|---|---|---|
| `existing_id` 为空 | `create` | owner 模式：库内有则沿用，否则新生成；路径 A：空（方言 token） |
| owner 模式 + 库内 secret 非空 | `reuse` | 库内 secret 原样（**禁止轮换**） |
| owner 模式 + 库内 secret 空 | `rebuild` | 新生成（旧 hook 是 token-as-secret，不可沿用） |
| 非 owner（路径 A）+ 库内 secret 空 | `reuse` | 空（沿用方言 token 语义） |
| 非 owner（路径 A）+ 库内 secret 残留（B→A 升级） | `rebuild` | 空（VCS 侧仍是旧 secret，无法比对 → 重建） |
| `remove_webhook` 失败 | `error` | 空，且不写 token |

密钥生成只在 `create`/`rebuild` 且 `owner_webhook=True` 时发生。

## 3. 分档实现

### S1（B 档，先上线止血）— 复用判定统一

- `repo_manager.py` 新增 `resolve_webhook_reuse()` + 模块常量 `WEBHOOK_REUSE_*`。
- `_setup_kwargs_fn`：`_github_style(secret, _wh_token, owner_webhook)` 改为
  「owner 模式且有 secret → 下发 `webhook_secret`」，不再依赖 `use_path_b`。
- 四个入口改为调用 helper 并按下发结果建/复用：
  - `repos.py` 通用 `host_repo` 复用分支；
  - `repos.py:create_new_repo` 内联托管；
  - `repos.py` GitHub 专线（行为保持：owner 恒 True）；
  - `repos.py:repair_host`。
- 删旧失败从「warning + 复用」改为结构化失败：不写 secret、不写 token，
  `host_status=webhook_mismatch` / `step=webhook_mismatch`。

### S2（C 档）— 建 hook 不再缺省用调用方 token

`setup_github_webhook` 删除 `if not webhook_secret: webhook_secret = api_token`：
缺密钥时**生成随机密钥并回写 `managed_repos.webhook_secret`（回读确认）**，token 只
用于鉴权建/删 hook。回写失败则删掉刚建的 hook 并 loud fail —— 绝不留下「上游新密钥、
库内旧值」。这样修掉的是「调用方 token 当验签密钥」的根因，而不是把该链路直接判死
（`vcs/github.py` 的端口仍以空密钥调用，属存量形态）。

### S3（A 档）— 读路径收敛

- `mgmt_local.get_repo_webhook_config` 优先级：`webhook_secret` → `_repo_credential(repo_key,
  "webhook")` → 平台 webhook 列（平台列仅作末位存量兼容：S82 后凭据单写 rc、该列已冻结）。
- 返回体新增 `webhook_secret_source`（`webhook_secret` / `platform_column` /
  `repo_credential` / `none`），验签失败日志据此归因。
- 灰度顺序固定为「写库对齐 → 双读校验 → 切读 → 清理 rc 冗余行」，由 S4 对齐任务承载。
- **平台列读回先解密**（复审 R2）：`managed_repos.<p>_webhook_token` 写侧是
  `_encrypt_repo_secret`（N3 密文）。本单把平台列提到 rc 之前，若不解密，path A 仓
  （`webhook_secret` 已被 `clear_path_a_stale_secrets` 清空）会拿密文当 HMAC 密钥 →
  验签恒失败。读回统一 `_decrypt_repo_secret`（历史明文原样返回），解不开则置空回落
  rc，密文绝不进入验签。

### S4 — 存量对齐 + 对账 + repair ping

新增 `src/domains/mgmt/user/webhook_alignment.py`（与 `user_db` 同层，纯函数 + 幂等任务）：

| 能力 | 函数 | 说明 |
|---|---|---|
| 存量对齐 | `align_webhook_secrets()` | owner 模式且 secret 空的仓逐仓 generate → remove → setup → 写库 → 清 token 列；单仓失败记 `webhook_pending` 不阻塞；**删旧成功而建新失败时清空 `webhook_id`/`webhook_secret`**，下一轮走 create（否则按旧 id 删旧 404，pending 永不收敛） |
| 对账 | `reconcile_signature_rejects(...)` | 读拒绝台账，仅密钥类 reason 触发 rebuild；同仓 1h 冷却；全 provider、仅已托管仓 |
| ping 校验 | `probe_github_webhook_ping(...)` → `ok/mismatch/unavailable` | `github_web` POST `.../hooks/{id}/pings` 后轮询 `GET .../deliveries?per_page=5`（默认 3 次）。**只认 `delivered_at` 晚于本次 POST 起始时刻的 ping 投递，并只取其中最新一条**判定：最新一条 2xx → `ok`；最新一条非 2xx → `mismatch`（唯一允许重建的取值）；读不到本次投递（含「窗口内只有上一轮历史 ping」）→ `unavailable`，保留 hook 不重建。非 `github_web` 跳过 |

`repair_host` 在 reuse 后对 `github_web` 方言做 ping 校验：`mismatch` → 强制 rebuild 一次，
仍失败 → loud fail（`webhook_mismatch`）；`unavailable` 保留 hook（不把读不到投递当成不一致）。

**路径 A 清 stale secret 失败必须 loud fail**（复审 R3）：`add_managed_repo` 对空值是「保留
已存值」，所以 `clear_managed_repo_webhook_secret` 是唯一清理入口。五个调用点
（`create_new_repo` ×2、`host_repo` 复用/新建、`repair_host`）检查其返回值：失败即
`webhook_mismatch` + 502（`error_code=WEBHOOK_SECRET_CLEAR_FAILED`）/ 结构化 error，
不得按「已托管」收尾——否则库内仍按 stale secret 验签，该仓继续全量 403。

### S5（复审收口）— 写 bot token 与「hook 密钥」解耦

owner 模式（`github_web` 方言）的验签密钥恒为平台随机密钥。`update_managed_repo_bot_token`
/ `auto_upgrade_path_b_repos` 写 bot token 时保留既有列写口径，但**不再清
`webhook_secret`**（`_owner_webhook_provider` 只按方言判定，不掺路径 A/B —— 路径 B 的
gitcode/gitee/gitlab 写 bot token 后本就切路径 A，必须继续清 secret）。否则读路径
secret 优先会退化为平台列 token，与上游随机密钥错位 → 403。

调度首轮延迟从 120s 收敛到 15s：空密钥仓的回填尽早完成，缩短「已切读、未对齐」的窗口。
上线顺序仍建议：先 `run_webhook_alignment_once()` 跑一轮（apply）再切读；存量里
「secret 非空但上游是旧 token」的仓由拒绝台账对账（15min + 同仓 1h 冷却）收敛。

## 4. 影响面

| 模块 | 改动 |
|---|---|
| `src/domains/mgmt/user/repo_manager.py` | 新增 helper + 常量；`_setup_kwargs_fn` 语义；`setup_github_webhook` 去缺省 |
| `src/domains/mgmt/routes/repos.py` | 四入口改调 helper；repair 增 ping 校验与重建一次 |
| `src/domains/contracts/local/mgmt_local.py` | 读优先级 + `webhook_secret_source` |
| `src/domains/mgmt/user/webhook_alignment.py` | 新增（对齐 / 对账 / ping）；失败收敛与 ping 轮询 |
| `src/domains/mgmt/user/db.py` | `clear_managed_webhook_state` / `set_managed_repo_webhook_secret` / `get_platform_webhook_token`；owner 模式写 bot token 不清 secret、重建失败保留 hook id |
| `src/domains/mgmt/admin/config_store.py` | 换发按方言取密钥（github_web 随机 + 落库） |
| `tests/mgmt/test_issue_5374_scenarios.py` | 新增：S1–S8 场景用例 |
| `tests/mgmt/test_issue_5374_webhook_secret_alignment.py` | 新增 |
| `tests/runtime/test_issue_372_round2_audit.py` | 源级守卫随实现迁移（删旧失败守卫指向唯一实现） |

## 5. 风险

| 风险 | 缓解 |
|---|---|
| 切读瞬间存量 token 仓全拒 | 对齐未完成仓 secret 仍空 → 自然回落旧路径 |
| 删旧失败静默复用 | `action=error` + 不写 secret/token + 结构化失败 |
| 对账误重建正常仓 | 仅密钥类 reason、仅已托管仓、同仓 1h 冷却 |
| 四入口收敛回归 | 决策表单测 + 现有 webhook 用例全量回归 |
| ping 增加上游调用 | 仅在修复路径，且只在 `github_web` 方言；轮询上限 3 次 |

## 6. 复审收口（第 3 轮）——存量可恢复 + 切读安全 + 换发同源

### S6 存量可恢复（令牌候选链）

`webhook_alignment._default_token_candidates(repo_key)` 返回**有序候选**：

```
托管人个人令牌 → 平台 webhook token 列（历史 admin OAuth token）→ rc 'webhook' 行
→ 仓库级 bot → 全局 bot
```

- `align_webhook_secrets` 逐候选尝试「删旧 + 建新」：删成功后不再重复删（第二次必 404），
  建新失败换下一个候选；全部失败才记 `webhook_pending`（不写 secret）。
- 缘由：GitHub owner 模式托管写 `host_user_id=0`（`repos.py:2486`），只按「托管人 → bot」
  两级取时整批只能拿 bot token，而 GitHub 用 bot 建 hook 被伪 404（#4787）。
- `db.get_platform_webhook_token(repo_key)` 按平台卡列名读并解密（列已冻结但历史值仍在）。

### S7 切读安全（path A 清理 + 双读分歧日志）

- `webhook_alignment.clear_path_a_stale_secrets()`：`webhook_secret` 非空且**非 owner 模式**
  的仓 → 只清 secret（不重建 hook、无网络调用）；`apply=False` 只盘点。
  挂进 `run_webhook_alignment_once()` 的 `stale_cleared` 阶段。
- `get_repo_webhook_config` 在命中 `webhook_secret` 时补算「旧优先级会取到哪一路」，
  不一致打 `webhook dual-read divergence`（只记来源，不记值）；不改优先级。

### S8 换发同源（全局 bot token swap）

`config_store._swap_webhook_secret(provider, new_token)`：`github_web` 方言返回
`(True, 随机密钥)`，其余平台返回 `(False, new_token)`；写库阶段 owner 模式同时落
`managed_repos.webhook_secret`，rc 的 `webhook` 行写同一密钥（不再写 token）。

### S9 托管链自愈与状态保留

- `repo_manager.ensure_github_hook_consistent(...)`：复用后 ping 校验；健康不动，
  不一致删旧重建一次，重建失败返回 `error` 由调用方 loud fail（`WEBHOOK_MISMATCH`）。
- `resolve_webhook_reuse(..., remove_args_provider=...)`：取令牌的函数惰性求值，
  纯复用不调用（缺 owner token 不再 400）；rebuild 才取。
- `_update_repo_bot_token` owner 分支 `webhook_id=COALESCE(NULLIF(?,0), webhook_id)`：
  重建失败传 0 时保留库内 hook id（对齐任务按 `webhook_id>0` 筛选，清零即失联）。

## 6b. 评审收口（第 4 轮：跨域接口 / 可观测 / 审计 / 边界防御）

| 项 | 落点 | 说明 |
|---|---|---|
| A11 跨域读 | `insight/observability/webhook_rejects.aggregate_recent()` + `insight.public.webhook_reject_aggregates()` | mgmt 侧只调 public；读失败上抛，`run_webhook_alignment_once` 记 `reconcile.error` |
| C3 审计 | `insight.public.audit_track_event()` | align/rebuild/stale_clear 成功与失败分支各一行，detail 不含密钥值 |
| A13 指标 | `kernel/webhook_metrics.ALIGNMENT_METRIC` + `record_alignment()` | 随 `install(registry)` 注册；aligned/pending/rebuilt/cleared/failed/cooled 六态 |
| CS3-08 边界防御 | `probe_github_webhook_ping()` 三态 | 只有**本次 ping 事件**的非 2xx 投递才重建；无 ping 投递/读失败一律 `unavailable`，保留 hook（`ensure_github_hook_consistent` 返回 `unknown`）。历史 push/issues 的 2xx 不得当成本次通过（防假健康） |
| CS1-14 重复实现 | `repo_manager.remove_repo_webhook / create_repo_webhook / rebuild_repo_webhook` | align / rebuild_managed / ensure 共用；密钥统一 `new_webhook_secret()` |
| CS1-17 死代码 | `_default_token_resolver` 旧实现删除 | 唯一口径为 `_default_token_candidates` |
| CS4-02 日志风暴 | `mgmt_local._dual_read_log_due()` | 同仓 1h 一条，进程内限长 2048 |
| CS4-22 全局状态 | `_save_cooldowns` 超 24h 淘汰 + 上限 4096 | 冷却只做节流信号，淘汰最多多重建一次 |
| CS2-04 命名 | `_now_ts` | 明确是 epoch 秒 |

### 6c 第二轮复审补口

| 项 | 落点 | 说明 |
|---|---|---|
| F1 指标注册 | `webhook_metrics.install()` 增建 `alignment` Counter | 之前只有常量与写入函数，`record_alignment` 命中 KeyError 被吞 → 指标恒不存在 |
| F2 成功路径日志 | `probe_github_webhook_ping` 的 POST/GET 各一条 info（attempt/条数/状态码） | 破坏性决策（删重建）必须可归因 |
| N2 已删 hook | `remove_repo_webhook` 对 404 幂等成功 | 否则每轮卡删旧 404、候选耗尽 → 永 pending |
| F4 对账候选重试 | `build_repo_webhook_with_candidates()` 共用 | 对账与对齐同一健壮性；首选令牌伪 404 也能换下一个 |
| N4 repair 判据 | `repair_host` 改调 `probe_github_webhook_ping` | 布尔兼容层会把 unavailable 压成 False → 读不到投递即删健康 hook；repair 两处（复用后、重建后）都只认 `PING_MISMATCH` |

### 6d 第三轮复审补口（head f13343c2）

| 项 | 落点 | 说明 |
|---|---|---|
| A7 长锁扫描 | `webhook_alignment._paged_scan()` | 每页短锁 + `fetchone` 逐行（不用 fetchall），锁外解析/网络；`check_async_blocking` 相对 dev 零增量（276 = base） |
| CS3-08 pending 行 | `_owner_mode_rows` 筛选 | `webhook_id>0 OR host_status='webhook_pending'`，删旧成功建新失败的仓下一轮仍会被选中 |
| N3 rc 解密 | `_default_token_candidates` | rc `webhook` 值经 `_decrypt_repo_secret` 后再入候选（明文兼容期解不开按原值） |
| A8 跨域锁 | `runtime.public.distributed_lock()` | mgmt 不再 import `runtime.engine.task_lock`，R4 边回落 |
| 测试桩迁移 | 两个 repair 用例 | 桩改为 `probe_github_webhook_ping`（mismatch/ok），并补 unavailable 保留 hook 用例 |
| CS1-17 死代码 | 删除 `_default_token_resolver` | 候选链为唯一口径 |
| CS1-14 repair 旁路 | repair 重建 | 删旧走 `remove_repo_webhook`、密钥走 `new_webhook_secret` |

## 7. 场景表（S1–S14，与 `tests/mgmt/test_issue_5374_scenarios.py` 一一对应）

| 场景 | 用户旅程 | 期望 | 用例 |
|---|---|---|---|
| S1 | 存量 GitHub 仓无托管人令牌 | 候选链先取平台列的历史 admin token | `test_s1_alignment_prefers_historical_admin_token` |
| S2 | 第一个候选 404 | 自动换下一个候选并成功 | `test_s2_alignment_retries_next_candidate` |
| S3 | 所有候选失败 | 记 `webhook_pending`，不写新密钥 | `test_s3_all_candidates_failed_marks_pending_without_secret` |
| S4 | path A 仓残留 secret | 只清 secret；owner 模式不清 | `test_s4_path_a_stale_secret_is_cleared_only_for_non_owner` |
| S5 | 全局换发 bot token | GitHub 随机密钥落库；GitCode 仍 token | `test_s5_global_swap_uses_random_secret_for_github` |
| S6 | 复用已有 hook | ping 健康不动 / 不一致重建一次 / 重建失败 loud fail | `test_s6_reuse_ping_self_heals` |
| S7 | 纯复用、无 owner token | 不再 400；rebuild 时才取令牌 | `test_s7_pure_reuse_does_not_require_owner_token` |
| S8 | owner 重建失败 | 库内 `webhook_id` 保留 | `test_s8_owner_rebuild_failure_keeps_hook_id` |
| S9 | 对齐成功 | 指标 + 审计各一条（审计不含密钥） | `test_s9_alignment_result_has_metric_and_audit` |
| S10 | GitHub 复用分支接线 | 常量导入齐全 + 接自愈 helper | `test_s10_github_reuse_route_wiring` |
| S11 | 指标注册 | `collect()` 可见 `grape_webhook_alignment_total` 且可自增 | `test_s11_alignment_metric_is_registered` |
| S12 | 上游 hook 已删 | DELETE 404 视为成功，继续建新 | `test_s12_remove_missing_hook_is_idempotent` |
| S13 | 对账重建 | 首选令牌 404 时换下一个候选 | `test_s13_reconcile_rebuild_retries_candidates` |
| S14 | repair_host 判据 | 只用三态 probe；unavailable 不重建 | `test_s14_repair_host_uses_tri_state_probe` |

路由级行为覆盖：`tests/mgmt/test_github_webhook_owner_token.py::TestHostRepoReuseBehavior`
直接驱动 `host_repo` 的 GitHub 复用分支（复用+库内密钥 → 返回「已托管（复用已有 webhook）」、
不写令牌列），本 PR 修好后该文件 38 passed（dev 同口径）。

真机限制：S5 的上游建 hook 用真实令牌打 GitHub API 未在单测内执行（假 provider）；
S1/S2 的候选顺序以 DB 读取函数打桩验证，生产库分布（86/69/60/4）需只读账号核对。

| 切读后未对齐仓短暂 403 | 调度首轮 15s 起跑 + 拒绝台账对账（15min）收敛；上线前可先跑一轮 apply |
## 复审整改（第 4 轮）

| 编号 | 发现 | 落地 | 锁它的用例 |
|---|---|---|---|
| R1（Required） | ping 判定取「最近 5 条中任意一条 2xx」，历史 ping 会把当前失败的 hook 判成健康 → 跳过重建 | `probe_github_webhook_ping` 以 POST 起始时刻为界，只取**本次**投递的最新一条 | `TestGithubPingVerify::test_stale_2xx_ping_cannot_mask_current_failure`、`test_only_stale_ping_is_unavailable`、`TestPingRetry::*` |
| R2（Required） | 平台列是 N3 密文，读回未解密 → 拿密文当 HMAC 密钥 | `mgmt_local.get_repo_webhook_config` 平台列 `_decrypt_repo_secret`（明文兼容、解不开回落 rc） | `TestWebhookReadPriority::test_platform_column_ciphertext_is_decrypted`、`..._legacy_plaintext_passes_through` |
| R3（Required） | 五处 `clear_managed_repo_webhook_secret` 丢弃 bool，失败仍返回「已托管」 | 五处检查返回值：失败落 `webhook_mismatch` 并 loud fail | `test_repair_host_stale_secret_clear_failure_is_loud`、`test_s16_host_repo_path_a_clear_failure_is_loud` |
| S1（Suggestion） | `verify_github_webhook_ping` 布尔兼容层已无生产调用方 | 删除（测试改用三态 probe） | `test_s14_repair_host_uses_tri_state_probe` 仍锁 repair 侧 |
| S2（Suggestion） | `_hook_missing_error` 用 `"404" in 文本` 兜底，5xx 报文里的 404 会误判成「hook 已删除」→ 双 hook | 只认结构化 `status_code == 404` | `test_s15_hook_missing_only_accepts_structured_404` |

原「单列」的两项现处理如下：**C1 已在本单内落修**（见下节，零迁移、只动本单引入的
读写点）；R4（path A 的 B→A 迁移仓缺少「清 secret + 按方言 token 重建」自愈通道）
仍待维护者拍板是否本期覆盖。

## C1 落修：`webhook_secret` 信封加密（原 Issue #5972）

本单把该列升格为验签单一事实源后，它直接参与 `X-Hub-Signature-256`，属可逆凭据材料，
而写侧仍是明文（库读权限即可伪造该仓投递）。

| 方向 | 位置 | 处理 |
|---|---|---|
| 写 | `add_managed_repo`（UPDATE / INSERT） | 本次传入的明文过 `_encode_webhook_secret`；未传值的「保留已存值」分支是密文直通，不二次加密 |
| 写 | `set_managed_repo_webhook_secret` | 落库前加密；回读比对**先解密再比明文**（不用 `rowcount`：SQLite 报匹配行数、MySQL 报实际改变行数） |
| 写 | `config_store.global_bot_token_swap` | 写上游 hook 用明文 `_wh_secret_value`，写库用 `_wh_secret_db`（两处不可混用） |
| 读 | `get_webhook_secret` / `get_webhook_verify_token` / `get_webhook_token_by_repo`（provider 精确 + 无 provider 两分支）/ `get_webhook_secret_by_repo_key_any` | 锁内只取快照并决定来源，**解密与 rc 回落一律在 `db_lock` 外**（A7/CS7-02） |
| 读 | `mgmt_local.get_repo_webhook_config`（runtime 验签真正用的契约） | `webhook_secret` 与平台列同口径解密；失败置空 → 回落平台列 / rc |

兼容与失败方向：`token_urlsafe` 字符集不含冒号、信封必含两个 → **无冒号即历史明文，
零迁移可读**；解密失败（缺 kid / 坏信封）**fail-closed 返回空串**并告警（不含值），
绝不把密文当 HMAC 密钥（那会让该仓投递全量 403 且无线索）。审计的「值是否变化」判据
同步改为**解密后比明文**，否则每次复用都会因 nonce 不同白刷一条 `webhook.rebuild`。

用例：`tests/mgmt/test_issue_5374_c1_secret_encryption.py`（7 条，真库 sqlite：信封形态、
不二次加密、set 回读、存量明文、缺 kid fail-closed、六读点一致、换发须加密后落库）。
既有 `test_github_webhook_owner_token.py::...submitter_token_not_global_bot` 的
「落库值与 hook 上一致」改为「库里是密文 + 解密后一致」（语义不变，观测点随数据形态迁移）。

## 复审整改（第 6/7 轮：审计覆盖面、数值五源、前端 i18n）

| 编号 | 发现 | 落地 |
|---|---|---|
| R1（Required，CS8-05/CS2-04） | path A 首建无 create 留痕；`clear` 原语无条件写 `secret_cleared` 假事件 | 四个托管入口在建 hook 成功后调 `_audit_hook_created(...)`（`action=create`，`reason=<entry>:no_existing_hook`）；`clear_managed_repo_webhook_secret` 只在 `rowcount != 0` 时落行（无该行/本来就空不落） |
| R2（Required，CS7-02） | `add_managed_repo` 在 `db_lock` 临界区内写审计（审计自己还要拿锁 + 算哈希链 + 重试） | 审计移到 commit 之后、`with db_lock` 之外，与 clear/set 原语同口径 |
| R3（Required，CS1-14） | `WEBHOOK_MISMATCH` ×3 + `WEBHOOK_SECRET_CLEAR_FAILED` ×2 的错误体在路由层复制 5 份 | 收口为 `_webhook_mismatch_http()` / `_secret_clear_failed_http()` 两个唯一构造点；判据由 `_apply_webhook_reuse()` 统一抛 |
| R4（Required，CS1-01） | `host_repo` 762 行、本轮再内联 ~90 行判定/自愈/502 | 复用判定 + error→502 下沉 `_apply_webhook_reuse()`（mark 由入口注入），GitHub 专线与通用分支共用 |
| Suggestion（CS3-01） | `_record_outcome` / `record_alignment` 裸 `except: pass`，指标缺失不可定位 | 保留 best-effort，降级为 `log.debug`（带 provider/outcome） |
| Suggestion（CS2-01） | `str(e)[:200]` ×8、`per_page=5`、`attempts=3` 裸写 | 提 `_ERR_TEXT_MAX` / `_DELIVERY_PAGE_SIZE` / `_PING_ATTEMPTS` / `_PING_POLL_INTERVAL_SEC` / `_PAGED_SCAN_SIZE` 常量 |
| Suggestion（CS7-08） | `stop_webhook_alignment_scheduler` 无生产调用 | 仅 `server_tasks.py` 的 `start_mgmt_tasks` / `stop_mgmt_tasks` 单点登记（其余启动点不注册，不留孤立注释） |
| 需人工复核（CS3-08） | `_delivery_time` 对无时区 `delivered_at` 返回 naive datetime，与 aware 比较抛 TypeError | 无 tzinfo 的结果按 UTC 归一（与 GitHub `...Z` 契约同口径），解析失败仍返回 None |
| D1（BLOCKED） | `host_status=webhook_mismatch` 未 key 化、无 zh/en 两份、前端无映射 | `common.host_status_webhook_mismatch(_compact)` + `dv2.host_webhook_mismatch` 中英双写；`host-status.js` 与 `DashboardView.vue` 增分支，且该状态**不拼后端中文 detail** |
| B2（Critical） | 重试/分页类数值无五源 | 见下「数值占位登记」；`attempts/per_page/page_size` 与 `ALIGN_LOCK_TTL_SEC` 均为具名常量 + 本表登记 |

### 数值占位登记（五源⑤：具名常量 + 待决策，缺实测不写终值）

| 常量 | 值 | 位置 | 缺哪种测量 |
|---|---|---|---|
| `_PING_ATTEMPTS` | 3 | `webhook_alignment.py` | GitHub `deliveries` 生成时延分布（p50/p95） |
| `_DELIVERY_PAGE_SIZE` | 5 | 同上 | 同上（多次轮询命中率） |
| `_PING_POLL_INTERVAL_SEC` | 1.0 | 同上 | 同上 |
| `_PAGED_SCAN_SIZE` | 200 | 同上 | `managed_repos` 行数 + 单页持锁耗时 |
| `ERR_TEXT_MAX`（`repo_manager`，`webhook_alignment` 复用同一对象） | 200 | `repo_manager.py` | 目标列宽与日志检索需要 |
| `RECONCILE_WINDOW_SEC` | 900 | `webhook_alignment.py` | 需「拒绝发生 → 台账可见」延迟实测（与调度周期同阶） |
| `ALIGN_LOCK_TTL_SEC` | 4 × interval | 同上 | 生产规模单轮 apply 耗时 P95 |
| `COOLDOWN_SEC` / `_COOLDOWN_TTL_SEC` / `_COOLDOWN_MAX` / `ALIGN_INTERVAL_SEC` / `_INITIAL_DELAY_SEC` | 已有 rationale | 同上 | 已有本文件记载（源①），随实测可调 |

### 审计台账口径（避免按前缀检索时选错表）

- 前台（托管/修复入口、写库原语）→ `audit_logs`（mgmt 哈希链，`log_audit`），`operator_id` 记操作者。
- 后台（对齐/对账/清理任务）→ `grape_t_obs_track_audit`（insight 域，`insight.public.audit_track_event`）。
- `webhook.rebuild` / `webhook.stale_clear` 两名在两张表都会出现：查「谁在这个入口换的 hook」看 `audit_logs`；查「后台这轮跑了哪个仓」看 track audit。

## 复审整改（第 9 轮：换发路径审计、调度唯一登记、数值收口）

| 编号 | 发现 | 落地 |
|---|---|---|
| C3 / F1（Critical） | `global_bot_token_swap` 删 hook、建 hook、改写 `webhook_secret` 全路径无审计 | 函数内新增 `_audit_swap()`：删旧失败 → `action=error, reason=remove_failed`；建新失败 → `error/setup_failed`；写库失败 → `error/db_update_failed`；成功 → `rebuild|create` + `replaced|created`（detail 只记 repo_key/provider/hook_id/action/reason，不落令牌） |
| A8 / CS7-08（Required） | 调度器被重复登记（`main.py`/`grape_server.py` 的 lifespan 各自 start，`start_mgmt_tasks` 内也 start；start 在 mgmt 组、stop 在 worker 组） | 只保留 `start_mgmt_tasks` 内唯一 start（句柄记入 `h["webhook_alignment_started"]`）；stop 移入 `stop_mgmt_tasks`；两个 lifespan 的直接 start/stop 全删——非幂等函数每进程只会有一条 15min 循环 |
| CS2-04 / CS8-05（Required） | rebuild 后建 hook 的 create 行 reason 写 `no_existing_hook`，与「旧 hook 刚被删」的事实相反 | `_audit_hook_created(..., after_rebuild=)`；四个入口按 `reuse["action"]==REBUILD` / `_ping_retry_hid` 传值，reason 变 `<entry>:after_rebuild` |
| B2 / CS2-01（Critical） | `repo_manager.py` 裸 `[:200]`；`window_sec=900` 裸字面量 | `ERR_TEXT_MAX` 提为 `repo_manager` 的唯一常量并复用于 `webhook_alignment`；`RECONCILE_WINDOW_SEC=900` 具名并登记上表 |
| CS3-01（Suggestion） | `webhook_metrics.record_alignment` 指标写失败裸 `pass` | 降级为 `log.debug`（provider/outcome/异常），不阻断任务 |
| CS8-03（Suggestion） | 3 处源码字符串断言（502 体计数、入口接线文本、三入口 start/stop 文本） | 改为行为级：`_apply_webhook_reuse` 失败分支断言 502 契约字段；`start_mgmt_tasks`/`stop_mgmt_tasks` 驱动断言调度回调恰好各一次；保留 AGENTS §5 的「seam 必须委托唯一实现」守卫 |

