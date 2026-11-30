# Issue #4453 方案设计

目标分支 `weekly-13-sandbox`（基线 tip `3eebf30a9`），开发分支 `feat/issue-4453`。

## 1. 服务端：活性三态判据（S-C2 / S-C3 / S-C4 / S-C6）

唯一函数 `runtime/public/__init__.py::cloud_sandboxes_active_count(provider_ids)`，
签名不变、传空列表返回 0 的语义不变，内部换成三态判据：

| 台账行情形 | 判据 | 结论 |
|---|---|---|
| 有 `task_id` 且任务行存在 | `agent_tasks.status NOT IN ('completed','failed','cancelled','timeout_failed')` | 活（精确） |
| 有 `task_id` 但任务行不存在 / 无 `task_id` | `last_refresh_at` 在窗口内（`CLOUD_SANDBOX_ACTIVE_WINDOW_S`，默认 1800s） | 活；超窗=僵尸 |
| `last_refresh_at` 为空/格式异常 | 一律判僵尸，`last_error` 记原值 | 僵尸（宁可放过、不误堵吊销） |

cutoff 用 Python `datetime.now(timezone.utc).isoformat()` 生成后**字符串比较**，不依赖 SQL 时间函数
（SQLite/MySQL 同构）。`agent_tasks` 归 runtime 域，判据全程单域，无跨库 JOIN、无子查询回 mgmt（X1）。

新增 `reconcile_stale_cloud_sandboxes(provider_ids=None, window_s=None)`：僵尸 `creating/running`
行置 `state='stale'` + `last_error='stale: <原因>'`；**先 SELECT id 再 `UPDATE … WHERE id IN`**
（规避 MySQL 1093 自引用限制）；不删行、不调平台。

消费方：

- `mgmt/routes/settings.py` revoke 门禁：`reconcile_stale_cloud_sandboxes(_pids)` →
  `cloud_sandboxes_active_count(_pids)`，保留 fail-open `except Exception: pass`（算不出就允许吊销，
  方向正确）；409 文案改为「当前有 N 个活跃沙箱（任务未结束）」。
- `runtime/routes/runtime.py` 流控端点 `provider-configs/{pid}/active-sandboxes` 改调同一函数。
- `runtime/routes/runtime.py` 列表端点 `GET /cloud-sandboxes` 读前跑一次 reconcile。

## 2. 服务端：强杀失败回写（S-C5）

`runtime_kill_cloud_sandbox` 的 `kill_failed` 分支先回写
`state='kill_failed', last_refresh_at=now, kill_attempts=kill_attempts+1`，挂在 #3527 既有
「读命中域优先 + 0 行回退另一域」结构上（新增 `_mark_sandbox_kill_failed_on_domain` 同款双域回退）。
`kill_failed` 不在门禁计数集内，不再挡吊销。这是 `kill_attempts` 的首个真实写者。

## 3. Worker：egress 上报（W7/C1）

`cloud_worker.py` egress 分支：kill 前先取 `_sid = getattr(_sandbox, '_sandbox_id', '')`；
kill 后 `await asyncio.shield(client.report_sandbox_status(tid, …, sandbox_id=_sid, state="killed",
provider=…, provider_id=…))`；返回值改带回 `_sid`。消费方 `agent.py` 不读该 dict 的 `sandbox_id`
做分支，改值安全（N1）。

## 4. 探测缓存（W8 / W9 / W10）

- **W8 版本键**：写段加 `worker_version`（归一化后），读段比对：当前版本与缓存不一致/缺键 →
  **整文件视为空缓存（不删文件）** + INFO `probe-cache invalidated: reason=worker_version old=.. new=..`；
  读到空串 → WARN `worker.version 读取为空` 不作废（防 cwd 不符读到陈旧/空戳时每次重启全量重探）；
  缺键报 `reason=worker_version (missing)`。版本来源**只读复用**
  `agent._read_local_worker_version()` + `normalize_worker_version()`，不改 agent.py、不新增手工版本常量。
- **W10 TTL**：`PROBE_CACHE_TTL`（env，默认 86400）单条 `probed_at` 超期只剔该条不整文件作废
  （治热修不换戳场景 24h 自愈）。
- **W9 后台化**：删掉启动时 `await _report_providers_once()`；`_probe_retry_loop` 首轮立即跑（不再
  先 sleep 120）；`asyncio.Lock` 串行化 `_report_providers_once`（probe loop 与 watch 唤醒互斥，
  防同模板双探、配额双耗）；`_probe_fail_count` 初值由 retry loop 首轮自跑提供。
  `_amain` 新序：register → `create_task(probe_loop)` → 启动对账（W5）→ `create_task(sweep_loop)`
  → `_cloud_run_loop`。

## 5. 账本（W1）

新增 `src/domains/runtime/agents/sandbox/ledger.py`，纯标准库。append-only JSONL，每行一个状态
快照，同 `row` 取最后一行（last-write-wins）；>1000 行压缩为「每行仅保留最新状态」的快照，
同目录 `.tmp` + `os.replace` 原子替换。按 `sandbox_id` 进程内锁；坏行逐行 try-parse 跳过并留痕。

字段：`row`(uuid) / `sandbox_id` / `request_id` / `task_id` / `issue_id` / `repo_key` /
`purpose`(task|probe) / `owner`(credential_uid[:8]) / `created_at`(epoch) / `lease_expires_at` /
`hard_deadline` / `state` / `kill_attempts` / `last_error`(截断 200)。

状态机：`creating →(拿到 id)→ running →(kill 成功/404)→ killed`；kill 失败 3 次 → `kill_failed`
→（收割重试）→ `killed`；平台无此箱 → `lost`（不重试仅记录）；creating 超 120s 无 id → `lost`。

`get_ledger()` 在无 `CLOUD_WORKER_CREDENTIAL_UID` 锚时返回 `None`——A 机器/调试路径自动跳过记账
不报错（X4 / W3「ledger 不存在则跳过」）。

## 6. 建箱归属（W2）

`backends/cubesandbox.py::_do_create`：`Sandbox.create(..., metadata={grape_owner, grape_purpose,
grape_task, grape_row})` 四键；owner=`credential_uid[:8]`，缺失显式 `grape_owner=server`（X4）；
`timeout` 默认 TTL+60（任务 960 / 探针 360）。`creating` 行先落账，拿到 id 回填。

## 7. 租约 + 硬上限（W3）

`agents/executor.py::_run_cloud_sandbox::_refresh_loop`（仅云沙箱分支内）：续租
`refresh(duration=900)`、周期 180s；每次续租写账本 `lease_expires_at`；超 `hard_deadline`
（env `CLOUD_WORKER_SANDBOX_MAX_LIFETIME`，默认 14400）即 kill + 置位，由主流循环以
`lease hard deadline exceeded` 明确错误 fail 任务。普通 worker 不建云沙箱，线程根本不启动。

## 8. 收割（W4）+ 对账（W5）

`cloud_worker.py::_sandbox_sweep_loop`：60s。候选过滤（顺序即短路）：①账本 owner==本实例且
state∈{running,kill_failed,creating}；②排除本进程活跃任务集；③`lease_expires_at+120s < now`
或 `now > hard_deadline`；④`creating` 无 id 行按 `request_id`/`grape_owner` 平台回查一次，
命中补 id 转 running，否则置 lost。动作 connect+kill，**404/not found=成功（置 killed）**；
失败 3 次（2/4/8s 退避）置 `kill_failed` 且 `kill_attempts++`，**下轮不放弃**；遇平台「资源不足」错误码走退避
留痕（N3）；与 finally kill 共用按 sandbox_id 进程锁防双杀。探针/任务箱按 purpose 取不同 TTL
阈值。平台调用一律经 `backends/cloud_base` / 平台适配器既有方法（X2）。

`_amain` 启动对账：账本未终结行 × `Sandbox.list()` 活箱交集按同规则处理；账本有平台无 → `lost`；
**平台有账本无且 `metadata.grape_owner==我` → 只报告**（D3），报告按 `grape_purpose`
（task/probe/server/未知）分列（X5）；`grape_owner=server` 的箱收割判定显式跳过。

## 9. 探针纳账（W6）

`_probe_templates_engines` 建箱时传 `purpose="probe"`：打 `grape_owner` + `grape_purpose=probe`
标签、TTL 300s、`hard_deadline=created_at+900`；kill 失败的箱由它已在账本中交收割线程，不只进
内存 `_leak_watch` set。

## 10. 前端（S-C7 / S-C8）

`RuntimesView.vue::revokeCredential` 的 `catch` 判 `e.status === 409`：取
`e.detail.active_sandboxes`，`showConfirm` 二次确认（文案：「N 个任务仍在运行；继续吊销只清台账，
平台侧沙箱不会被杀，将按其超时自行回收」），确认后
`post('/settings/runtime-credentials/'+cid+'/revoke?confirm=true')`；其余错误走原 toast；取消无副作用
（`API.post` 无 params 位，`confirm` 必须拼 path）。批量 5 处全在 DevSpace 创建失败自动回收链，
对象是刚生成、worker 未注册建箱的新凭据，409 结构上不可达——轻量核对确认 confirm 通道可用即止，
不做深度改造。

`shell/locales/{zh,en}/runtimes.json` 新增 `credential.revoke_blocked_title` /
`revoke_blocked_body` / `toast_revoke_forced`。改 Vue 必须 `npm run build` 重产 static-dist
（该目录 gitignore，构建产物不入库，部署时生成）。

## 11. 测试策略

定向 pytest（`env -u PYTHONPATH python3 -m pytest <file> -q`，禁全量）。新增
`tests/runtime/test_issue_4453_cloud_worker_hardening.py` 覆盖：活性三态判据（AC3/4/5）、
reconcile 不变量（AC9）、强杀失败回写（AC6）、egress 上报源级断言（AC2）、流控同判据（AC8）、
探测版本键/TTL/后台化（AC10/11/12/13/14/15）、账本原子/坏行/压缩（AC19/20）、建箱 metadata/
timeout（AC21）、租约+硬上限（AC26/28）、双判据防误杀（AC24/25）、平台漂移单向安全（AC29）、
普通 worker 零 diff（AC30）。