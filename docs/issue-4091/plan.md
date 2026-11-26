# Plan — Issue #4091 实施方案

## 改动落点

| 文件 | 类型 | 改动 |
|------|------|------|
| `src/kernel/repo_key.py` | 新增 | A2A 目标仓错误码常量 + `outbound_repo_key_error()` 出站硬校验（纯函数，无 DB/域依赖） |
| `src/domains/runtime/a2a_repo_scope.py` | 重构 | `ResolutionError`、`RepoKeyResolution.resolution_source/probe_key/error()`、`resolve_a2a_repo_scope()`、`outbound_target_error()`、`bot_account_names()`；删除 `defaulting to` |
| `src/domains/runtime/event_store.py` | 新增 | `record_a2a_resolution_failure()`：解析/上游失败统一落 `events` 终态 `failed` |
| `src/domains/runtime/routes/webhook.py` | 修改 | `_authorize_a2a` 去掉 defer 放行、`_repo_unregistered` fail-closed + 终态落库 + 结构化 400、出站硬校验、409/门禁响应补 `error_code`/`repo_key`/`resolution_source`/`idempotency_key` |
| `tests/runtime/test_issue_4091_a2a_target_resolution.py` | 新增 | 5 类失败路径 + 回归用例 |
| `tests/runtime/test_3055_issue_ident_hardening.py`、`tests/runtime/test_agent_internal_auth.py` | 修改 | 断言随语义变更更新（`fallback_warning` → 结构化失败；defer 放行 → 403 fail-fast） |

## 数据流

```
POST /api/a2a
  └─ _resolve_a2a_repo_scope(repository)          # 单点解析（explicit / managed_repos / 失败）
       ├─ resolved=True  → repo_key（派发用）
       └─ resolved=False → error(): code=A2A_TARGET_NOT_MANAGED | A2A_MANAGED_LOOKUP_FAILED
                           probe_key（仅可达性探测）
  └─ _authorize_a2a()      # 未托管 + 无匹配/信任域 token → 403 + error_code（不再 defer 放行）
  └─ _repo_unregistered    # 需正向证据：探测 ok → 幂等补录；其余 → record_a2a_resolution_failure() + 400
  └─ outbound_target_error(repo_key, skip_provider_check=True)  # 非空两段 / 无空白 / owner 非 bot 账号
                                                       # provider 白名单由注册表证据取代（见决策表）
  └─ 派发链路             # 409 / 门禁跳过响应带 error_code+repo_key+resolution_source+idempotency_key
```

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 未命中 `managed_repos` | fail-fast + 错误码，不再 default 前缀 | default 即事故路径：未注册键打上游必然 404，把可诊断的解析失败拖成远端错误 |
| 可达性探测 | 保留，但只作为「正向证据」且与派发解耦 | 仓库可能真实存在只是注册缺口；探测成功才补录，失败落终态 |
| `managed_repos` 查表异常 | fail-closed（当作未注册，需正向证据） | 原 fail-open 让「查不到」等价「已注册」，是静默丢单的放大器 |
| `defer to downstream` | 删除放行分支 | defer 语义 = 已交付；未经下游确认不得使用 |
| 错误码来源 | `kernel.repo_key` 单点常量 | 路由、事件、技能回执共用一套码，避免字面量分叉 |
| 端点内 provider 白名单 | 显式跳过（`skip_provider_check=True`） | 到达出站校验时仓库必已由 `managed_repos` / 探测 ok 补录背书（原 `not _repo_unregistered` 恒为真＝失效判据）；运行时平台卡枚举退化（老 worker 无 `configs/platforms`）会误拒已注册 gitee/github 仓。`A2A_TARGET_INVALID_PROVIDER` 由探测结论 `unsupported` 给出，与该维度解耦 |
| `resolution_source` 取值 | `explicit` / `managed_repos` / `""` | 与 Spec 的 `caller_param` 同义（显式带前缀的 repository 即调用方参数） |
| 事件字段落库 | 复用 `events.payload` JSON | 不新增 DDL，避免 migration 风险（Spec Risks 已标注） |

## 测试计划（TDD：先失败后通过）

1. `RepoKeyResolution.resolve("grape_dev_bot/grape-skills")` → `resolved=False`、
   `error().code == "A2A_TARGET_NOT_MANAGED"`、`attempted_keys` 覆盖全部 provider 候选、
   `failure_warning()` 不含 `defaulting to`。
2. `resolve_a2a_repo_key()` 未命中返回 `""`（不再返回猜键）；命中已注册仓返回注册键且
   `resolution_source=="managed_repos"`；显式前缀 → `"explicit"`。
3. `outbound_repo_key_error()`：bot 账号名 owner → `A2A_TARGET_ACCOUNT_OWNER`；空/无两段 → `A2A_TARGET_INVALID_KEY`。
4. `_authorize_a2a` 未托管仓库 + 无 token → 403 且 `detail.error_code == "A2A_TARGET_NOT_MANAGED"`。
5. 端点：未注册仓 + 探测 `not_found` → 400 结构化（`error_code=A2A_UPSTREAM_NOT_FOUND`）
   且 `events` 落 `failed` 行，payload 含 `error_code`/`repo_key`/`resolution_source`/`attempted_keys`。
6. 端点：未注册仓 + 无正向证据（无 token）→ `A2A_TARGET_NOT_MANAGED` 终态，且不调用上游探测。
7. `_a2a_skip_response(..., status_code=409, error_code=..., repo_key=..., idempotency_key=...)`
   → 409 body 保留原始幂等键与理由。
8. 回归：`grape-dev/grape-skills` 已注册时正常解析（`resolution_source=="managed_repos"`）。
9. 平台卡枚举退化（`provider_prefixes()=={"gitcode"}`）时，已注册 gitee 仓在端点内仍正常派发
   （provider 白名单不误拒注册表背书的键），而账号名 owner 仍被拒。
10. 探测结论 `unsupported` → `A2A_TARGET_INVALID_PROVIDER`（与 `no_token` 的
    `A2A_TARGET_NOT_MANAGED` 可区分）。

## 风险与缓解

- 硬校验可能打到依赖宽松回退的存量调用 → 探测通道保留（正向证据），只把「无证据」的路径 fail-fast。
- `managed_repos` 与真实仓库不同步 → 错误码带 `attempted_keys`，运维可区分「注册遗漏」与「拼写错误」。
- 与 #4087 并行改动 → 硬校验与解析函数单点收敛，两侧共用。