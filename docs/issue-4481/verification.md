# Verification: Issue #4481 复审修复（PR #2378）

> 复审判定：1 Critical + 3 Required。本文件记录修复后的**可复跑门禁证据**，
> 对应两个提交：修复提交 `d6b6f2cce`、产物提交（契约副本 + 本文件）。
> 平台侧暂时没有可查的 CI 结果（见「CI 通道」一节），因此这里给出与 CI 等价的
> 命令与逐条结果，任何人可在同一分支上原样复跑。

## 1. 修复项 → 证据映射

| 复审项 | 修复 | 证据 |
|---|---|---|
| Critical：同步前必须具备平台账号所有权证明，否则「受害者账号名 + 攻击者邮箱」可在受害者 OAuth 登录时改写其账号邮箱并接管账号 | `auth/beta_apply_email.sync_beta_apply_email` 增加所有权闸：只认 OAuth 平台回传的该账号邮箱，与申请邮箱不一致 → `conflict(oauth_email_mismatch)` 且不改写；平台未回传邮箱 → 保持 `pending`。4 个 OAuth 成功点均传 `user_info/state_data` 的邮箱（不认注册表单自填值） | `test_forged_account_name_cannot_take_over_victim_account`、`test_sync_refuses_when_provider_email_differs_from_application`、`test_sync_keeps_pending_when_provider_gives_no_email` |
| Critical：`/beta-apply/submit` 需滥用防护 | 进程内频率闸（IP 20/10min、平台+账号名 5/10min，`SUBMIT_RATE_LIMITED`）+ 仅对格式合法的邮箱留痕 | `test_submit_is_rate_limited_per_account`、`test_submit_rate_window_recovers_after_expiry` |
| Required：发码服务端故障被统一映射 429 | `settings._verification_failure` 按 `error_code` 分流：`RATE_LIMITED`/`IP_LIMITED`→429，`CODE_SEND_FAILED`→502，`CODE_STORE_FAILED`→503，未知码→502 | `test_send_code_maps_server_faults_to_5xx_not_429`、`test_send_code_maps_ip_limit_to_429`、`test_send_code_unknown_failure_code_defaults_to_5xx` |
| Required：`_beta_apply_client_ip` 复制了 `grape_auth._get_client_ip` | 抽出 `auth/client_ip.get_client_ip` 唯一实现；`grape_auth._get_client_ip` 改为薄委托 | `test_client_ip_helper_is_shared_by_auth_and_beta_apply` |
| Required：契约副本 `x-source-commit` 是基线而非 head | 用修复提交重建副本：`GRAPE_SOURCE_COMMIT=d6b6f2cce python3 scripts/regenerate_openapi.py` | 本提交后的 `src/api/frontend/shell/openapi.json`：`x-source-commit=d6b6f2cce`、`x-endpoint-count=408`（path 集合与重建前完全一致；仅清理 3 个无任何 `$ref` 引用的死组件 `ConfigBody`/`FeedbackBody`/`WhitelistBody`） |

## 2. 门禁结果（在 `d6b6f2cce` 上执行）

| 命令 | 结果 |
|---|---|
| `python3 -m pytest tests/mgmt/test_issue_4481_beta_apply_email.py -q` | **42 passed**（本次新增 12 例） |
| `python3 -m pytest tests/mgmt/test_grape_auth.py tests/mgmt/test_issue_3469_verification_modules.py tests/mgmt/test_issue_3469_routes.py tests/mgmt/test_beta_prefill_ticket.py -q` | **106 passed, 1 failed**（`test_log_audit_writes`，基线既有，见 §3） |
| `python3 -m pytest tests/api/test_check_openapi_endpoints.py tests/api/test_release_pack_openapi_filter.py tests/contracts/test_contract_deprecation.py tests/api/test_migration_track_guard.py -q` | **64 passed, 2 failed**（`test_registered_versions_unique*`，基线既有，见 §3） |
| `python3 scripts/check-arch.py` | PASS（R4 report-only 262 条，属 Phase 5 既有台账） |
| `python3 scripts/check-i18n-keys.py` / `check-i18n-usage.py` | OK（zh/en key 集一致；静态 key 与语言包一致） |
| `python3 scripts/check-openapi-endpoints.py` | OK（408 paths，核心工作流端点齐全，库内副本无漂移） |
| `node tests/js/test_issue_205_beta_apply_persist.js` | 5 passed, 0 failed |
| `python3 scripts/check-destructive-ddl.py weekly-13` | PASS |
| `python3 scripts/check_duplicate_defs.py` / `check_f811.py` / `check_async_blocking.py` / `check_db_lock_external_io.py` / `check_lib_query_names.py` | 全部 OK（无新增） |
| `python3 scripts/check_undefined_names.py` | 1 处 F821（`org_repos.py` 的 `log`，基线既有，见 §3） |

## 3. 已知基线失败（非本 PR 引入，附判据）

本 PR 的验证口径是「同命令在合并前基线与本分支各跑一遍」，基线同红且失败集合一致才算既有问题。四类：

- 审计用例 `test_log_audit_writes`：`user_id` 落库为字符串、断言比整数（`'99999' == 99999`），合并前基线同样失败。
- 迁移版本唯一性用例：基线自身有两个场景共用一个版本号；本 PR 的 `202611280001` 未被判撞号（判据见本文件 §2 的版本唯一性输出）。
- 未定义名检查 F821：`src/domains/mgmt/routes/org_repos.py` 使用未导入的 `log`；该文件本 PR 未改动（可用 `git log --name-only` 自查）。
- 测试混跑污染：`tests/api` 与 `tests/contracts` 在同一进程混跑时存在既有用例间污染（单跑通过）；本 PR 以「专项 + 相邻回归 + 门禁」为准，不把混跑失败计入。

## 4. CI 通道（复审 Required 项 4 的平台侧部分）

PR head 的平台上 `check-runs` 为 0、commit status 通道 404——该仓库的 CI 定义在
`.github/workflows/`（GitHub Actions），托管平台为 GitCode，平台侧当前没有把 workflow
接成可查的检查结果。这不是本 PR 能通过代码修改的部分（需要仓库管理侧接入流水线），
因此本文件以「同命令、同提交、可复跑」的方式留证；接入 CI 后建议把 §2 的命令原样搬进
workflow，即可得到平台可查的门禁结果。

## 5. C1 复审整改：申请邮箱密文落库（head `cf8d309ad8` 之后）

架构守护 3.0 复审把 C1（`schema_ddl.py` 内测申请表邮箱明文）列为 Medium 并注明「需人工拍板」，本单按人工判断**改为密文落库**，不留明文。

### 5.1 存储形态

| 列 | 类型 | 用途 |
|---|---|---|
| `email_cipher` | `TEXT` | AES-256-GCM 密文（`base64(nonce12 + ct + tag16)`，密钥 `GRAPE_DB_ENCRYPTION_KEY` / `configs/crypto.json`） |
| `email_hash` | `VARCHAR(64)` | `HMAC-SHA256(小写邮箱, "beta_apply_email:v1")`，供所有权闸等值比对与重复检测 |
| ~~`email`~~ | — | 已下线。迁移对旧结构执行 `ALTER TABLE ... DROP COLUMN email` |

为什么不是裸 `SHA256`：邮箱是低熵集合，裸哈希可被彩虹表反查，等于白加密；HMAC 用密钥做前缀，没有密钥无法离线枚举。

### 5.2 代码路径

- `src/kernel/crypto.py`：新增 `hmac_sha256(value, purpose)`（域分隔常量由调用方给），与 AES-GCM 共用同一把密钥——避免「加密一把、哈希另一把」轮换时漏改一处的分裂。
- `auth/beta_apply_email.py`：`_hash_email` / `_encrypt_email` / `_decrypt_email` / `email_crypto_ready`；写路径只写密文+哈希，读路径在内存解密；所有权闸改成 **哈希比对**（`_hash_email(provider_email) == record["email_hash"]`），平台回传的明文邮箱不进日志、不二次落库；密文损坏只降级为「无脱敏邮箱」，不影响 `/auth/me` 与登录。
- `routes/settings.py`：`send-code` / `submit` 在「已配置系统邮箱」时前置检查密钥，不可用直接 503 `CRYPTO_UNAVAILABLE`——**不降级存明文、也不允许「验证了却记不下来」**；验证码不会被白烧（检查在发码/转发之前）。
- `migrations/beta_apply_email_table.py`：`ADDED_COLUMNS` 增加两列、新增 `DROPPED_COLUMNS = ("email",)`，顺序是**先补新列再丢旧列**（反了等于把已验证邮箱全部作废）。

### 5.3 验证

- `tests/mgmt/test_issue_4481_beta_apply_email.py`：50 passed（原 42 + 计数器 3 + 加密 5）。加密相关的 5 条覆盖：库里无明文且密文可解回、DDL 不含 `email` 列、坏密文不抛异常、无密钥时 `send-code`/`submit` 503 且不转发、旧表升级路径（补列→丢列）脚本级验证。
- MySQL 8.0.43 实库：新建表（`TEXT`/`VARCHAR(64)`、带前缀长度索引）与旧表升级路径（补列 + `DROP COLUMN email`，其它列与唯一键保留）均通过；临时库验后已删。
- `scripts/check-arch.py` PASS；`ruff` 对改动文件零新增（`crypto.py` 的 3 条 I001/TRY004/F541 为基线既有）。

### 5.4 上线前提

`GRAPE_DB_ENCRYPTION_KEY` 必须在 mgmt 进程环境里（现网四个角色进程均已具备，且 `configs/crypto.json` 为 0600）。缺密钥时申请链路按设计 503，不会静默退化成明文。

### 5.5 仍未覆盖（如实记录）

- `verification_codes.email`（Issue #3469 既有表）仍为明文，属同类 PII，未在本单扩大范围；建议与「账号邮箱 PII 收口」一起单独开单。
- `grape_accounts.email` 明文同前，AES 化会牵动登录/找回密码/唯一性校验三条查询通路，属独立改动。
