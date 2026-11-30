# Issue #4453 需求文档：云沙箱 worker 泄露加固

## 1. 背景

云沙箱 worker 存在三条独立但互相放大的泄露链路。近期观测窗口实测（量级：数千箱/周）：
平台数天内建箱达千级（主体是探测批），在 grape 账上零记录；一旦 worker 出事无对账依据，残留
每箱烧 2C2G 配额，累积即触发平台「资源不足」错误码（运营编号已脱敏）。

触发案例：凭据 `<credential_id redacted>`（单凭据多实例），台账行 `sandbox_id=<redacted>`、
task `<redacted>` 永久停留 `running`，凭据永久吊不掉。

> 运营数值与现网标识已脱敏（开源披露口径），原始出处见内部 QA 报告；设计 rationale 与链路
> 描述保持不变。

## 2. 三条链路与根因

| 链路 | 病（根因） | 药 |
|---|---|---|
| 吊销死锁 | egress 断言失败 kill 箱后不上报且丢 sandbox_id → 台账永久 running → 409 门禁只数 `state` 不看活性 → 凭据永久吊不掉 | W7 补 shield 上报；S-C2 活性三态判据；S-C3 懒清扫；S-C4 门禁先清扫后计数；S-C5 强杀失败回写；S-C6 流控/列表同判据；S-C7/C8 前端 confirm |
| 自建箱不能自灭 | 建箱无归属标签、无账本、租约无限续命、kill 失败 3 次后放手（reaper 不存在）、worker 被杀则平台上箱无主 | W1 盘上 JSONL 账本；W2 建箱归属标签/落账；W3 租约+硬上限；W4 60s 收割；W5 启动对账；W6 探针纳账 |
| 探测缓存 | `probe-state.json` 无版本键（升级不重探）+ 探测在启动关键路径同步 await（每模板建箱 20-40s，单批 8 → 每次重启判死 3-5 分钟，dispatched 任务回炉） | W8 worker_version 版本键；W9 探测后台化；W10 `PROBE_CACHE_TTL` 单条超期剔除 |

## 3. 目标（本次交付）

按四批顺序落地，32 条验收用例（A 吊销 / B 探测 / C 账本 / D 边界）全部可执行，★ 红线用例
（AC2/AC3/AC6/AC10/AC12/AC13/AC17/AC21/AC23/AC24/AC25/AC30）全绿。

## 4. 范围

**In（本次做）**

1. 吊销死锁：W7 egress 分支补 `shield(report_sandbox_status(killed))` 并回带 `sandbox_id`；
   `cloud_sandboxes_active_count` 换活性三态判据；新增 `reconcile_stale_cloud_sandboxes`；
   revoke 门禁先 reconcile 后计数；强杀失败回写 `kill_failed`+`kill_attempts+1`；流控/列表同判据。
2. 探测：缓存写/读 `worker_version`；启动去同步探测 + retry 首轮立即跑 + `asyncio.Lock` 串行；
   `PROBE_CACHE_TTL` 单条超期剔除。
3. 账本/租约/收割/对账：新增 `ledger.py`；建箱 metadata 四键 + `timeout` TTL+60；
   续租 900s/周期 180s + 4h 硬上限；60s 收割线程；启动对账（只报告）；探针箱纳账。
4. 前端：`revokeCredential` 消费 409 + 二次确认；locales 文案。

**Out（本次不做）**

- 吊销不 kill 平台箱（只置 `orphaned`），平台箱按其自身 TTL 回收；
- 不删台账行（保留对账依据）；
- 不加定时 reaper（懒清扫由吊销门禁触发「读即修正」——A1 整改后 GET 列表不再触发写副作用，多副本下定时器是重复写者）；
- 不动 `orphaned` 语义；不做平台级全局清理器；不做 pause/恢复；
- 不涉引擎对接域（descriptor/引擎注册/路由）、不涉 Windows worker、不涉普通 worker。

## 5. 关键设计值

| 项 | 值 |
|---|---|
| 账本形态 | JSONL（append-only，>1000 行压缩为快照，`.tmp`+`os.replace` 原子替换） |
| 账本路径 | `/var/lib/grape/cloud-worker/workers/<key8>/sandboxes.jsonl`（key8=`credential_uid[:8]`） |
| 续租 | `refresh(duration=900)`，周期 180s。rationale：TTL=900 容忍 5 个连续续租周期（180s）丢失，周期抖动/瞬时 GC 不致误杀；见下「时序兼容」 |
| 任务箱 TTL | 900s（+宽限 120s）。rationale：同上；宽限 120s 覆盖收割判定与服务端观察的传播差，900+120 < 服务端 1800s 窗口（单向安全） |
| 探针箱 TTL | 300s（`hard_deadline` = created+900s）。rationale：探针即建即杀，300s 为建箱+探测+上报留余量，hard_deadline 3×TTL 防平台侧悬挂 |
| 建箱 `timeout` | TTL + 60（任务 960 / 探针 360）。rationale：超时略宽于 TTL——先让租约到期判 lost，timeout 只是兜底（不会先于 TTL 触发误判） |
| 硬上限 | `CLOUD_WORKER_SANDBOX_MAX_LIFETIME`，默认 14400s（4h）。rationale：覆盖最长任务时长 + 平台侧 PVM 回收周期的保守上界，env 可覆盖 |
| 服务端活性窗口 | `CLOUD_SANDBOX_ACTIVE_WINDOW_S`，默认 1800s。rationale：2×(TTL+宽限)=2040s 的下界取整到 1800s，worker 死后最迟 1020s 箱死、1800s 内吊销可行 |
| 探测缓存 TTL | `PROBE_CACHE_TTL`，默认 86400s。rationale：负缓存命中跳过建箱探测，避免每轮 20-40s×N 模板探测开销；模板变化由 refresh 主动失效，TTL 仅兜底（<undecided: 需模板变更到达间隔测量>） |
| 收割周期 | `CLOUD_WORKER_SWEEP_INTERVAL`，默认 60s。rationale：≈ 续租周期 180s 的 1/3——一箱租约内至少扫 3 轮，过期后 ≤60s 内被收割，先于服务端 100s reap 观察窗 |
| 账本压缩阈值（临时默认） | `CLOUD_WORKER_LEDGER_MAX_ROWS`，默认 1000（env 可覆盖；<undecided: 需单凭据稳态箱数分布测量>） |
| 探测重试起始退避（临时默认） | `PROBE_RETRY_BASE_BACKOFF_S`，默认 120s（env 可覆盖；<undecided: 需探测失败率×平台负载测量>） |
| creating 超时（临时默认） | `CLOUD_WORKER_CREATING_TIMEOUT_S`，默认 120s（env 可覆盖；<undecided: 需建箱耗时测量>） |
| LLM 凭据 env_error 重试（临时默认） | `CLOUD_WORKER_LLM_CRED_RETRIES`=2 / `CLOUD_WORKER_LLM_CRED_BACKOFF_SECONDS`="2.0,4.0"（env 可覆盖；<undecided: 需 env_error 发生率与恢复时延分布>） |
| sweep 退避表上限（临时默认） | `CLOUD_WORKER_SWEEP_BACKOFF_MAX_ENTRIES`，默认 1000（env 可覆盖；<undecided: 需退避条目峰值测量>） |
| 130597 sweep 退避步长/上限（临时默认） | `CLOUD_WORKER_SWEEP_BACKOFF_STEP_S`=60 / `CLOUD_WORKER_SWEEP_BACKOFF_CAP_S`=300（env 可覆盖；<undecided: 需资源不足事件持续时长分布>） |
| 强制回队竞态守卫窗口（临时默认） | `GRAPE_FORCE_REQUEUE_GUARD_S`，默认 60s（env 可覆盖；<undecided: 需真实滞后消息批间隔测量>） |
| 平台清点超时（临时默认，B2 整改） | `CUBESANDBOX_LIST_TIMEOUT_S`，默认 20s（env 可覆盖；对齐同文件清点类调用 10/30 量级取中；<undecided: 需平台 Sandbox.list P95 耗时分布测量>） |
| CLI 探活超时（临时默认，B2 整改） | `GRAPE_CLI_PROBE_TIMEOUT_S`，默认 10s（env 可覆盖；<undecided: 需 `grape --version` 冷启动耗时分布测量>） |
| 启动对账元数据上限（临时默认） | `CLOUD_WORKER_RECONCILE_MAX_METADATA`，默认 200（env 可覆盖；<undecided: 需单凭据稳态箱数分布测量>） |
| 启动对账时间预算（临时默认） | `CLOUD_WORKER_RECONCILE_BUDGET_S`，默认 10s（env 可覆盖；<undecided: 需对账耗时×箱规模分布测量>） |

时序兼容：worker 租约 TTL 900s + 宽限 120s < 服务端活性窗口 1800s——worker 停止续租后平台箱
最迟 ~1020s 已死，服务端 1800s 窗口放行吊销，方向一致不冲突。

## 6. 红线（违反即整批不合入）

| # | 红线 |
|---|---|
| X1 ★ | 禁跨域子查询/JOIN 回 mgmt：活性判据读任务终态只许经 runtime 域单源 |
| X2 ★ | 禁新增裸 SDK import：收割/对账平台调用一律经 `backends/cloud_base` 既有方法/适配器 |
| X3 | `ledger.py` 纯标准库，不反向 import executor/cloud_worker |
| X4 | 服务端建箱 owner 缺省写 `grape_owner=server`，不抛错不空键 |
| X5 | 启动对账按 `grape_purpose` 分列且只报告 |
| X6 ★ | 只动云沙箱链路（引擎对接域 / Windows worker 安装链 git diff 为空） |
| N1 ★ | 普通 worker 零改动：`agent.py` 零 diff，`_read_local_worker_version()` 函数体不改 |
| N2 ★ | 防误杀双判据：账本内有 或 `metadata.grape_owner==本实例`，否则只报告 |
| N3 | sweep 遇平台「资源不足」错误码退避留痕，不硬顶 |
| N4 | 不新增上报端点 |

## 7. 验收

32 条用例详见交付书 §六；代码级用例在 worktree 跑定向 pytest，平台级用例（AC17/18/21/23/24/25/26/32）
需沙箱实例实测，时间类用例可临时调小 env 加速。本次提交附代码级用例的真实执行证据。