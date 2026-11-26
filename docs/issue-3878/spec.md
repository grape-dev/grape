# Spec: Issue #3878 — 被撤权 runtime 凭据无限重注册：止损 + 可定位 + 可区分

> 基线：`arch-weekly-11-ljt` | 类型：缺陷修复（P3，观测/止损）| 关联仓：`grape-dev/grape-admin`（控制台）
> 分支形态：基线 force-rewrite 后，`feat/issue-3878` 以**新基线为底 + 本单增量**重建（lint.yml/alerts.yml 均为基线全量追加，不覆盖基线内容）。

## 目标

凭据被撤销/轮换（401/403，**不可恢复错误**）后，不再被当成瞬时网络抖动无限放大：

- **客户端止损**：停止周期重注册，落本地可见终态 + 一条 ERROR 告警；网络/5xx/超时维持既有退避。
- **服务端可定位**：拒绝日志补齐可对表的定位字段（token hash 前 8 位 / 凭据候选诊断 / device_name / engine_id / UA），并按 IP/prefix 聚合「窗口内 N 次」告警指标（聚合一条，不逐条刷屏）。
- **控制台可区分**：引擎列表新增「凭据失效（401）」状态，与「网络离线」区分，提供一键重签 / 清理入口。

成功标准（可量化）：

- 401/403 后不再固定 300s 无限重注册（周期/强制两档均停），本地有可见终态文件与 ERROR 日志；换新 token（hash 变化）或删除终态文件前，重启不再发注册请求。
- 网络类错误（status=0 / 5xx 重试耗尽）仍按既有退避语义重试（测试覆盖两类分支）。
- 服务端拒绝日志含 `hash` 前 8 位、凭据候选状态（revoked/unknown + 候选行 device_name/engine）、UA；按 (ip, hash8) 聚合计数，窗口内达阈值只发一条聚合 ERROR + Prometheus 计数器。
- 控制台引擎列表可区分 `credential_invalid` 与 `offline`，并支持重签/清理。

## 现状（生产实测 + 代码根因）

- Loki 实测：单引擎 1h 48 条 / 6h 342 条 / 24h 1,190 条 `runtime credential rejected`；网关同窗口 `POST /api/runtime/register → 401` 22 条/小时；同 IP 其余引擎 claim/heartbeat 全 200 → 单引擎凭据失效被当作瞬时错误放大，非网络问题。
- `src/domains/runtime/engine/agent.py::_reregister_cycle` 按 `RUNTIME_REREGISTER_INTERVAL`（默认 300s）无条件重注册：401 经 `_reregister` 上抛退出，但 daemon/看门狗拉起后**同一 token 再注册再 401**；claim 循环的兜底 `except Exception` 把 claim 401（`CredentialRevokedError`）当普通失败吞掉 → 心跳连败 → 强制重注册 → 又 401。403 在 `client._request` 里回 `None` + `last_http_error.status=403`，与网络抖动同路无限退避。无本地终态、无告警、无「换 token 才恢复」的闸门。
- `src/domains/runtime/routes/runtime.py::_auth_credential`（行 200-218）拒绝仅记 `prefix={token[:10]}` + IP：多引擎同 IP（现场 5 台同 IP）时无法定位引擎/设备；无凭据候选诊断（该 hash 是否曾存在/已吊销）；无聚合告警指标。
- 控制台（grape-admin）引擎健康派生只有 `online/recently_lost/offline/about_to_gc`，凭据被吊销的引擎只显示「离线」，与网络离线不可区分；无重签入口。

## 范围

In：

- 客户端（`agent.py`）：`_reregister_cycle` 按状态码分流——401/403 → 永久错误：写本地终态文件（`~/.grape/worker-credential-state.json`，token sha256 锚定）+ `RUNTIME_CREDENTIAL_INVALID` ERROR 告警（device/engines/prefix）+ 上抛退出（退出码 42）；网络/5xx/超时保持既有退避。claim/claim_by_tag 的 401 不再被兜底 except 吞掉。启动时（`main()`）终态闸门：token hash 匹配 → 不发任何请求直接退出 42；注册成功清除终态（换新 token 自动失效）。
- 服务端（`routes/runtime.py::_auth_credential`）：拒绝日志补 `hash` 前 8 位、UA、请求体可获取的 `device_name`/engine 名/runtime_ids（`request._body`，FastAPI body 预读缓存，best-effort）、凭据候选诊断（按 hash 查非 active 行 → `revoked` + 候选凭据名/设备名/其 engine 行；查无 → `unknown`）；新增 (ip, hash8) 滑动窗口聚合：窗口内达阈值发**一条**聚合 ERROR（每 key 每窗口最多一条）+ Prometheus 计数器 `grape_runtime_credential_rejected_total{ip_bucket,hash_bucket,diag}`（标签归一控基数，复用 insight observability registry，惰性接线）+ `deploy/alerts.yml` 告警规则。定位字段与 #4347 的按 IP 聚合摘要合成**同一条** WARNING（不双写、不放大刷屏）。
- 控制台（grape-admin）：引擎健康派生新增 `credential_invalid`（凭据行 status != active 优先于离线派生，新增而非替换）；引擎列表徽章/筛选/统计/卡片全量支持；`credential_invalid` 引擎开放「重签凭据」（服务端 `POST /api/admin/engines/{id}/reissue-credential`：仅 revoked 可重签，继承名称/scope/owner/device，新 token 仅返回一次，审计留痕）与「清理」（扩展 `deleteEngine`：凭据非 active 亦可删，保留进行中任务护栏）；引擎详情页徽章同步。
- 测试：客户端两类分支（401/403 终态 vs 网络退避）、终态幂等与启动闸门、服务端日志字段/候选诊断/聚合告警节流、控制台健康派生与重签/清理护栏。

Out：

- 凭据签发/轮换协议重设计（重签沿用既有签发协议，仅提供入口）。
- #3751 运维清理视角（同源观测，另行处理）。
- 全局 5xx/网络重试策略改造（仅明确 401/403 走永久分支，其余保持既有语义）。
- `probe_tags` 的 401 语义（`unauthorized`，Issue #4082 已裁定「不当凭据吊销」以免误杀 worker，不并入）。

## 验收

- [ ] 401/403 后：`_reregister_cycle` 不再进入下一轮周期重注册，本地终态文件 + `RUNTIME_CREDENTIAL_INVALID` ERROR 各恰好一条（幂等）。
- [ ] 网络/5xx 错误：`ok=False` 落回退避重试，不写终态、不上抛（测试覆盖两类分支）。
- [ ] 启动闸门：终态 hash 匹配当前 token → 不发注册直接退出 42；换 token / 删文件 → 正常注册；注册成功后终态清除。
- [ ] 服务端拒绝日志含 hash 前 8 位 / UA / device_name / engine 线索 / 候选诊断（revoked 带候选凭据与 engine 行）。
- [ ] (ip, hash8) 聚合：窗口内达阈值恰发一条聚合 ERROR + 计数器递增；未达阈值不刷屏。
- [ ] 控制台：`credential_invalid` 与 `offline` 分开展示，可重签（token 一次性返回）可清理（护栏保留）。
- [ ] 既有测试全通过 + 新增测试覆盖上述行为。

## 风险与缓解

| 风险 | 缓解 |
|------|------|
| 短暂 401 抖动被误判永久（提前放弃） | 仅服务端明确 401/403 进入终态；换 token / 删终态文件 / 重装即恢复；注册成功自动清终态 |
| 终态文件本身写失败/损坏 | warn-only：文件写失败仅告警，退出路径不受影响；损坏文件按「无终态」处理 |
| `request._body` 为 FastAPI 私有缓存 | best-effort + getattr 防御；缺失时回退 DB 候选诊断（撤权场景信息完整）；字段缺失打 `-` |
| 控制台新增状态影响既有统计 | 新增枚举不替换；旧「离线」语义对 active 凭据完全不变 |
| 聚合告警阈值不当 | `RUNTIME_CRED_REJECT_ALARM_THRESHOLD`/`_WINDOW` 可调；初值按现场观测（48/h ≈ 8/10min）取 5 次/10min |
| 敏感信息泄露 | 日志只落 hash 前 8 位 + 既有 10 位前缀；终态文件只存 hash/前缀，不存完整 token |
