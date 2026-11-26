# Plan: Issue #3878 — 状态码分流 → 终态闸门 → 拒绝可观测 → 控制台区分

> 目标文件：主仓 `src/domains/runtime/engine/agent.py`、`src/domains/runtime/routes/runtime.py`、
> `deploy/alerts.yml`；关联仓 grape-admin `HealthService/RuntimeDeviceService/RuntimeCleanupService/
> RuntimeCredentialService/RuntimeController/EngineManage.vue/EngineDetail.vue`。

## 1. 客户端：错误分类 + 本地终态（agent.py）

新增常量与助手（放在 `_credential_revoked` 事件旁，凭据失效语义聚集处）：

| 符号 | 语义 |
|------|------|
| `RUNTIME_CREDENTIAL_INVALID = "RUNTIME_CREDENTIAL_INVALID"` | 结构化告警标记（日志/Loki 同口径） |
| `CREDENTIAL_STATE_FILENAME = "worker-credential-state.json"` | 终态文件名（`cache_dir()` = `~/.grape`，`GRAPE_CONFIG_DIR` 可覆盖） |
| `_credential_state_path()` | 终态文件路径 |
| `_note_credential_invalid(client, device_name, installed, reason)` | 永久错误落终态 + ERROR 告警；**同 token 幂等**（已落终态直接返回，不重复写/刷） |
| `_credential_terminal_state_for(token)` | 当前 token 是否已处终态（sha256 全 hash 匹配；换 token 自动失效） |
| `_clear_credential_terminal()` | 注册成功后清除终态（自愈通道） |

`_reregister_cycle` 分流（唯一决策单点，三处调用方 4470/4860/4939 共用）：

- `_rereg` 抛 `CredentialRevokedError`（401）→ `_note_credential_invalid(reason="401 ...")` 后**原样上抛**（保留既有「上抛退出 42」语义与 `tests/kernel/test_credential_revoked_exit.py` 源级守卫）；
- `_rr is None` 且 `client.last_http_error.status ∈ {401, 403}` → 403 视为永久错误：落终态 + 上抛（401 分支兜底，对齐 Fake/旧客户端）；
- 其余（status=0 网络/重试耗尽、5xx 耗尽、其它 4xx）→ `ok=False`，维持调用方既有退避。

`_run_loop` claim 循环：兜底 `except Exception` **之前**加 `except CredentialRevokedError` 分支（此前被吞 → 心跳连败 → 强制重注册 → 401 循环）：落终态（幂等）+ `_credential_revoked.set()` + `break`，本轮剩余 rid 不再发请求，由既有 4883 检查统一退出。

`main()` 启动闸门（token 读取后、任何 HTTP 之前）：终态 hash 匹配 → stderr 提示 + `RUNTIME_CREDENTIAL_INVALID` ERROR + `SystemExit(42)`，**零请求**；`_amain` 注册成功后 `_clear_credential_terminal()`。

安全边界：终态文件只存 `token_hash`(sha256)/`prefix`(前 10)/device/engines/reason/marked_at，不存完整 token；全部 IO warn-only。

## 2. 服务端：拒绝可观测（routes/runtime.py）

| 符号 | 语义 |
|------|------|
| `_CRED_REJECT_STATE` + `_CRED_REJECT_LOCK` | (ip, hash8) → `{events: deque[ts], last_alarm: ts}` |
| `_cred_reject_threshold()` / `_cred_reject_window()` | env `RUNTIME_CRED_REJECT_ALARM_THRESHOLD`(默认 5) / `RUNTIME_CRED_REJECT_ALARM_WINDOW`(默认 600s) |
| `_record_credential_rejection(ip, hash8, diag)` | 滑窗计数 + 阈值聚合：达阈值且距上次聚合 ≥ 窗口 → `burst_alarm=True`（每 key 每窗口至多一条 ERROR） |
| `_cred_reject_metrics()` | 惰性接线 `Counter("grape_runtime_credential_rejected_total", labels=[ip_bucket,hash_bucket,diag])`，复用 `src.domains.insight.observability.registry`（函数级 import，对齐 event_store.py 既有手法；prometheus 缺席时静默桩） |

`_auth_credential` 拒绝路径改走 `_reject_credential(request, ip, token, row, hash8, diag, detail)`（**与 #4347 合并后的统一出口**）：

- 一条 WARNING：`_credential_reject_fields()` 生成 #3878 定位字段，追加在 #4347 的按 IP 聚合摘要之后（`runtime credential rejected: ip=... window_count=... action=... prefix=... hash=... ua=... device_name=... engines=[...] runtime_ids=[...] cred=...`）——分别写两条会破坏「拒绝日志恰好一条」，也会把 #4347 刚压下去的 741 条/小时刷屏重新放大；

- 请求体线索（best-effort）：`getattr(request, "_body", b"")`（FastAPI 在 solve_dependencies 之前已 `await request.body()` 缓存，0.162 实证；GET/无 body 端点取空）→ `device_name` / `runtimes[].name`（register）/ `runtime_ids`（heartbeat）；
- 候选诊断（db_lock 内一次查表）：`SELECT id,name,device_name,status FROM runtime_credentials WHERE token_hash=?`（不限 status）→ 命中 → `diag=revoked` + 候选凭据名/设备名 + 其 `agent_runtimes` 行（id+name，即 engine_id 候选）；未命中 → `diag=unknown`；
- 日志字段（追加在 #4347 摘要尾部）：`prefix=... hash=<h[:8]> ua=... device_name=... engines=[...] runtime_ids=[...] cred=... candidate_engines=[...]`；摘要头部仍是 #4347 的 `runtime credential rejected: ip=... window_count=...`（保留指纹前缀，Loki 既有查询不破；同一 IP 每 60s 至多一条，节流不放大刷屏）；
- 聚合告警：`runtime credential rejected burst: N rejection(s) in Ws from ip=... hash=... diag=...`（ERROR，含处置指引）。

`deploy/alerts.yml`：新增 `GrapeRuntimeCredentialRejected`（`sum by (ip_bucket, hash_bucket, diag) (increase(grape_runtime_credential_rejected_total[10m])) >= 5`，for 5m，含排查指引注释）。
**分组标签必须与指标标签同名同源**：指标侧为压基数已归一为 `ip_bucket`（IPv4 /24、IPv6 /48）/`hash_bucket`（token sha256 前 2 位）/`diag`；写成原始 `ip`/`hash8` 会被 Prometheus 丢弃分组标签，聚合退化为「每 diag 一个全局桶」且 annotation 渲染为空。定位靠日志 `hash=<前 8 位>`，指标只负责有界告警。回归看护：`tests/deploy/test_issue_3878_alerts_credential_rejected.py`（分组标签/指标名/annotation 引用/阈值窗口四项同源断言）。

**指标基数不变量（第四轮复审 Required）**：标签组合回收必须**连带** `_CRED_REJECT_METRICS.remove(ip_bucket, hash_bucket, diag)`——`prometheus_client` 不随组合「过期」自动回收 child，只 pop 内部字典会让 `/metrics` 时序与进程内存随组合轮换线性增长（复现实测 dict=500 而 registry child=19,999）。不变量：**暴露时序集合 ≡ 组合字典**（≤`RUNTIME_CRED_REJECT_MAX_SERIES` 默认 500 + 3 个 overflow 变体）。回归看护：`test_registry_children_stay_bounded_across_window_rotation`（走真实 `inc` 路径跨 4 个告警窗口轮换组合，断言 child 数不增长、被回收组合的时序从 registry 消失）。

**来源 IP 信任边界（第四轮复审 Minor）**：`_client_ip` 只在直连 peer 属 `TRUSTED_PROXY_IPS`（与 `mgmt.routes.grape_auth._get_client_ip` 同名同源，未设置时默认回环，覆盖 `deploy/nginx-grape*.conf` 的同机反代形态；`_cred_trusted_proxies` 为唯一信任来源，支持 IP/CIDR，显式置空 = 只认 TCP 对端）时才采信 XFF；采信时从**右往左**逐跳跳过受信反代取第一个非受信 hop（外部/前置反代仍可能是 `$proxy_add_x_forwarded_for` 追加语义，最左段可被客户端伪造；本仓 nginx conf 自 #4347 起改为覆盖式 `X-Forwarded-For $remote_addr`），否则回落 TCP 对端。**#4347 的限流键 `_auth_failure_key` 与本函数共用同一套信任判定**（原先 `_auth_failure_key` 取 XFF 最左段、`_client_ip` 取最右非受信 hop，两处口径分叉会让限流键被伪造段操控——「换 IP 绕预算 / 伪造受害方 IP 触发封禁」重新打开）。回归看护：`TestClientIpTrustBoundary`（5 例）+ `TestSecureBudgetKey`/`TestForgedXffHttpPath`（#4347 6 例）。

## 3. 控制台（grape-admin）

- `HealthService.engineHealth` 新增 3 参重载：`credentialStatus` 非空且 != active → `credential_invalid`（优先于离线派生）；2 参旧签名保留（本机直连/无凭据行路径行为不变）。
- `RuntimeDeviceService`：`ENGINE_HEALTH_CASE` 与 `engineHealthStats` SQL 首分支加 `WHEN rc.status IS NOT NULL AND rc.status != 'active' THEN 'credential_invalid'`；engineList SELECT 增 `rc.status` 行 → 3 参派发；engineDetail 同步。
- `RuntimeCleanupService.deleteEngine`：护栏扩展——`ar.status='offline'` **或** 其凭据非 active（`credential_invalid`）可删；进行中任务护栏保留。
- `RuntimeCredentialService.reissue(credentialId, operator)`：仅非 active（已吊销）凭据可重签——继承 `name`（追加 `-reissued-<MMddHHmm>`，总长截 64）/`scope`/`owner_name`/`device_name`/`scope_repo`，签发新 token（明文仅返回一次），既有 `issue()` 同协议 + 审计。
- `RuntimeController`：`POST /engines/{id}/reissue-credential`（engine → credential → reissue，`@AuditDesc("重签凭据")`）。
- 前端 `EngineManage.vue`：`BADGE`/`HEALTH_STATS`/筛选下拉增 `credential_invalid`（凭据失效（401），品红色系与离线区分）；`credential_invalid` 行动作区增「重签凭据」（确认弹窗 → 调重签接口 → token 一次性弹窗，对齐 CredentialManage 既有样式）与「清理」（复用删除弹窗，文案区分）；删除按钮可见条件扩为 `offline || credential_invalid`。`EngineDetail.vue` 徽章同步。

## 4. 测试

主仓 `tests/runtime/test_issue_3878_credential_reregister_stop.py`（客户端四分支 + 幂等 + 启动闸门 + claim 401 不再被吞）、
`tests/runtime/test_issue_3878_credential_reject_observability.py`（日志字段/候选诊断/聚合节流/计数器）；关联仓
`RuntimeCredentialReissueTest.java`（重签护栏）、`HealthService` 派生用例、`frontend/tests/engine-credential-invalid.test.mjs`（源级断言，对齐既有 .mjs 手法）。
