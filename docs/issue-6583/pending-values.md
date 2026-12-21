# Issue #6583 待决策数值（pending-values）

落地来源：MR !3671 第 1 轮架构自报 B2（Critical）占位法整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `DEFAULT_MAX_RETRIES = 2`（`src/domains/runtime/pipeline/dispatch_closure.py`，
  定义处，env `MAX_RETRIES` 可覆盖）：
  <undecided: 需要 infra 失败重派成功率与耗时分布实测来收敛
  （次数过多放大无效重派负载，过少漏掉瞬时 infra 恢复）>。当前 2 为临时工作值。

- `DEFAULT_RETRY_DELAYS = (30, 120)`（同上定义处，env `RETRY_DELAYS_SECONDS`
  可覆盖）：
  <undecided: 需要 infra 失败恢复时间分布（p50/p99）实测来收敛退避梯度
  （首段过短撞同一故障窗口，末段过长拖慢整体收敛）>。当前 (30, 120) 为临时工作值。

- `LAST_OK_REFRESH_SECONDS = 300.0`（`src/domains/runtime/im/channel_health.py`，
  定义处，env `LAST_OK_REFRESH_SECONDS` 可覆盖）：
  <undecided: 需要轮询频率与可用性判定延迟容忍度实测来收敛
  （间隔过大可用性陈旧窗口拉长，过小写库压力放大）>。当前 300.0 为临时工作值。

- `dispatch_transient_retry_max() → 2`（`src/kernel/config.py`，
  `GRAPE_DISPATCH_TRANSIENT_RETRY_MAX` env 可覆盖，0=关闭）：
  <undecided: 需要派发期瞬时失败恢复时间分布实测来收敛
  （次数过多放大无效重派负载，过少漏掉瞬时恢复）>。当前 2 为临时工作值。

- `CASCADE_AUDIT_WINDOW_HOURS = 24` / `CASCADE_AUDIT_SCAN_LIMIT = 500`
  （`src/domains/runtime/engine/service.py`，函数参数可覆盖）：
  <undecided: 需要无源补偿命中频率与巡检耗时实测来收敛
  （窗口过大重复扫描旧数据，过小漏掉跨窗口补偿；扫描上限同理）>。
  当前 24 / 500 为临时工作值。

- 场景市场留言字段上限 `scene_name 60 / problem 2000 / expected_flow 2000 / contact 120`
  （`src/domains/mgmt/routes/scenes.py`，无 env 覆盖，改值须发版）：
  <undecided: 需要用户留言字段长度分布实测来收敛
  （上限过大库表膨胀/前端渲染慢，过小截断有效描述）>。当前值为临时工作值。

- 场景实践分页 `page_size le=50`
  （`src/domains/mgmt/routes/scenes.py`，FastAPI Query 参数）：
  <undecided: 需要实践列表查询负载与用户翻页习惯实测来收敛
  （上限过大单次查询慢，过小翻页频繁）>。当前 50 为临时工作值。

## MR !3686 B2 新增数值（issues #6685/#6687/#6696/#6700）

- `WindowDeduper(window_seconds=60.0)`（`src/kernel/prompt_builder.py`，
  Issue #6700 guard 失败日志去重，无 env 覆盖，改值须发版）：
  <undecided: 需要 guard 失败按基址的触发频率分布测量来收敛窗口
  （过短→同一基址重复采样丢失降噪收益，过长→新基址失败被误去重）>。
  当前 60.0 为临时工作值。

- `_TMP_WARN_WINDOW_SECONDS = 300.0`（`src/domains/runtime/engine/engine_select.py`，
  Issue #6685 runtime WARNING 限频窗口，无 env 覆盖，改值须发版）：
  <undecided: 需要 runtime WARNING 限频窗口的告警量/时效测量
  （过短→同一失联节点重复告警，过长→新告警被误去重）>。
  当前 300.0 为临时工作值。

- `_TMP_WARN_STATE_MAX = 4096`（同上文件，Issue #6685 tmp warn 状态表上限，
  无 env 覆盖，改值须发版）：
  <undecided: 需要 tmp warn 状态表容量与内存测量
  （单进程 (runtime,cause) 去重键基数峰值）>。
  当前 4096 为临时工作值（2^12 常规档位）。

- `upgrade_marker_ttl_seconds() → 3600.0`（`src/domains/runtime/agents/termination_attribution.py`，
  Issue #6696 升级标记 TTL，env `GRAPE_UPGRADE_MARKER_TTL_SECONDS` 可覆盖，下限 60s）：
  <undecided: 需要升级窗口持续时间分布实测来收敛 TTL
  （过短→升级未完成标记已失效导致误判非升级重启，过长→升级后标记残留抑制重派）>。
  当前 3600.0 为临时工作值。

- `GRAPE_SILENT_TERM_SECONDS → 600.0`（同上文件，Issue #6696 静默终止阈值，
  env `GRAPE_SILENT_TERM_SECONDS` 可覆盖）：
  <undecided: 需要 worker 无输出静默终止的耗时分布实测来收敛阈值
  （过短→正常慢启动被误判静默超时，过长→真正卡死任务拖延收敛）>。
  当前 600.0 为临时工作值。

- `retry_limit() → 1`（`src/domains/runtime/engine/termination_redispatch.py`，
  Issue #6696 信号终止重派上限，env `TERMINATION_REDISPATCH_LIMIT` 可覆盖，下限 1）：
  <undecided: 需要 silent_timeout_sigterm 重派后二次成功率实测来收敛上限
  （过高→无效重派放大负载，过低→瞬时恢复机会被浪费）>。
  当前 1 为临时工作值。

- `_REPO_PIN_LIMIT = 10`（`src/api/frontend/shell/js/app.js`，
  Issue #6687 仓库置顶数量上限，仅前端限流提示，后端无该限制，无 env 覆盖，改值须发版）：
  <undecided: 需要置顶数量与用户使用分布实测来收敛上限
  （上限过大侧栏列表拥挤/存储压力，过小限制正常使用）>。
  当前 10 为临时工作值。

- `PARENT_CHAIN_DEPTH = 8`（`src/domains/runtime/agents/termination_attribution.py`，
  Issue #6696 父进程链采集深度，`parent_chain` 默认参数与 `failure_info.worker_context`
  截断共用同一常量，无 env 覆盖，改值须发版）：
  <undecided: 需要 worker 父进程链长度分布与归因诊断需要实测来收敛
  （过深采集开销增大且高层进程名无归因价值，过浅漏掉升级/调度层信号）>。
  当前 8 为临时工作值。

## MR !3729 B2 新增数值（Issue #6466）

- `_SAMPLE_TTL_SECONDS = 900`（`src/domains/runtime/engine/child_activity.py`，
  子进程活动采样缓存 TTL，无 env 覆盖，改值须发版）：
  <undecided: 需要任务子进程活动采样结果在任务期内的有效时长实测来收敛 TTL
  （过短→频繁全量 /proc 扫描开销，过长→陈旧快照误判活跃）>。
  当前 900 为临时工作值。

- `_SAMPLE_INTERVAL_SECONDS = 0.2`（同上文件，首次观测短间隔重采样等待，
  env `CHILD_ACTIVITY_SAMPLE_SECONDS` 可覆盖）：
  <undecided: 需要子进程 CPU tick 在短间隔内的增量分布实测来收敛采样间隔
  （过短→tick 增量低于时钟分辨率误判无活动，过长→阻塞停摆判定线程）>。
  当前 0.2 为临时工作值。

- `_CACHE` 上限 4096（同上文件，子进程采样缓存的最大条目数，无 env 覆盖，
  改值须发版）：
  <undecided: 需要单任务子进程数与缓存键基数峰值测量来收敛上限
  （过小→高频任务反复全量扫描，过大→缓存长期占用内存）>。
  当前 4096 为临时工作值（2^12 常规档位）。

## MR !3729 第 2 轮 B2 新增数值（既有常量五源补齐）

- `_PID_START_SKEW_SECONDS = 120.0`（`src/domains/runtime/engine/run_engine_status.py`，
  引擎存活判定 PID 时钟偏差阈值，无 env 覆盖，改值须发版）：
  <undecided: 需要同一主机 PID 复用间隔与时钟抖动分布实测来收敛阈值
  （过小→正常抖动误判引擎失联触发误重派，过大→pid 复用新进程误判存活漏掉重派）>。
  当前 120.0 为临时工作值。

- `_SUMMARY_MIN_BYTES = 64 * 1024`（`src/domains/runtime/engine/resource_stack.py`，
  Issue #6260 摘要生成最小输出大小，无 env 覆盖，改值须发版）：
  <undecided: 需要后台命令输出大小分布与关键行位置实测来收敛阈值
  （过小→频繁摘要扫描开销，过大→小输出漏掉关键行）>。
  当前 64KiB 为临时工作值。

- `_SUMMARY_SCAN_BYTES = 256 * 1024`（同上文件，Issue #6260 摘要扫描窗口上限，
  无 env 覆盖，改值须发版）：
  <undecided: 需要后台命令输出尾部关键行分布实测来收敛窗口
  （过小→关键行在扫描窗口外被漏掉，过大→单次扫描 IO 开销增大）>。
  当前 256KiB 为临时工作值。

- `_FOLD_LOCAL_SCAN_LIMIT = 200`（`src/domains/runtime/pr_issue_auto_close.py`，
  Issue #2075 折叠候选本地反查上限，无 env 覆盖，改值须发版）：
  窗口口径：SQL 内先按 `folded-into` 过滤再 `ORDER BY issue_number LIMIT`，上限只
  作用于已命中行，非折叠行不挤占窗口；仅在单仓折叠候选本身超上限时截断并记 warning。
  <undecided: 需要每仓折叠候选基数与反查耗时实测来收敛上限
  （过小→候选漏检，过大→merge 事件扫描放大）>。
  当前 200 为临时工作值。

## MR !4023 B2 新增数值（Issue #6939/#6909）

- `summarize_unresolved_required(max_len=300)`（`src/api/qa_gate.py`，
  函数参数可覆盖，无 env 覆盖，改值须发版）：
  <undecided: 需要 QA 结论含未闭环 Critical/Required 项数与句长分布实测来收敛
  截断长度（过短→摘要截断丢关键必修项，过长→派发上下文膨胀）>。
  当前 300 为临时工作值。

- `LINKED_WORKTREES_REASON_MAX_CHARS = 300`（`src/domains/runtime/engine/transient_retry.py`，
  LINKED_WORKTREES_INJECT_FAILED 诊断条目的 reason 存储截断长度，无 env 覆盖，改值须发版）：
  <undecided: 需要 LINKED_WORKTREES_INJECT_FAILED 原因文本长度分布 P99 与排障实际
  读取长度实测来收敛截断长度（过短→关键归因被截断，过长→agent_tasks.errors 单条膨胀）>。
  当前 300 为临时工作值。

- `_QA_CLOSED_BRIDGE_PAT` 上限 `{0,240}?`（`src/api/qa_gate.py`，
  闭环承接语中间文本最大匹配字符数，无 env 覆盖，改值须发版）：
  <undecided: 需要闭环承接语长度分布测量（含 commit subject 字数 P99）来收敛上限
  （过短→含完整 commit subject 的合法闭环句被截断漏判 fail，过长→跨失败信号首字符误吞）>。
  当前 240 为临时工作值（覆盖 git commit subject 常规上限 72 + 中文描述冗余）。

## 五源注释对照

每条待决策数值在代码定义处均带五源注释块，结构为：
1. 取值来源——本批新增 / 既有配置迁移
2. 上游约束——是否透传上游参数
3. 影响面——该数值控制的运行时行为窗口
4. 回退路径——env 覆盖变量名
5. 定案证据——<undecided: 需要什么实测来收敛>

## MR !4348 R1 B2 新增数值（架构复审 Critical）——R2 已定案（引用替换 <undecided>）

定案方法（MR !4337 先例同款：库默认值 + 仓内同类值众数，引用可查证）：
- httpx 库默认：0.28.1 `Client().timeout` 全档（connect/read/write/pool）5s
  （官方文档 https://www.python-httpx.org/advanced/timeouts/；本机实测四档均 5.0）。
- 仓内众数（grep 排除本批两个文件与测试，2026-12-21）：timeout=30 共 53 处、
  TTL=300 共 31 处、TTL=60 共 36 处、connect=5 先例 3 处。

- `_UPSTREAM_TIMEOUT = 30`（`src/api/pipeline_handoff_proxy.py`，mgmt→event handoff
  代理读超时，env `GRAPE_HANDOFF_UPSTREAM_TIMEOUT_S` 可覆盖）：
  仓内 30s 上游 HTTP 读超时众数（53 处：`vcs/api_client.py`
  CREATE_ISSUE_HTTP_TIMEOUT=30 / get_issue timeout=30.0、`event_pipeline.py`
  `_vcs_get_issue` timeout=30.0、`card_contract.py` _TIMEOUT_MAX=30.0 等）；
  handoff 上游同属「上游 API 单请求」档位，同档取同值，高于 httpx 库默认 5s。
  env 保留为线上 P95 实测后的收敛出口（不改代码）。

- `_CONNECT_TIMEOUT = 5`（`src/api/pipeline_handoff_proxy.py`，代理连接建立超时，env
  `GRAPE_HANDOFF_CONNECT_TIMEOUT_S` 可覆盖）：
  与 httpx 库默认 connect 超时一致（0.28.1 默认全档 5s，官方文档
  https://www.python-httpx.org/advanced/timeouts/）；仓内 connect=5 同值先例：
  `kernel/gsb/client.py` `httpx.Timeout(10.0, connect=5.0)`、
  `im/feishu_async.py` aiohttp `ClientTimeout(total=15, connect=5)` ×2 处。

- `_ISSUE_BODY_CACHE` TTL `300`（`src/domains/runtime/engine/target_repo_dispatch.py`，
  Issue 正文目标仓解析缓存，env `GRAPE_ISSUE_TARGET_CACHE_S` 可覆盖）：
  仓内正缓存 TTL 300s 众数（31 处：`issues_center.py` _ATTRIBUTION_POS_TTL_SEC=300.0、
  `vcs/api_client.py` _REF_404_TTL_MAX=300、`im/channel_health.py`
  LAST_OK_REFRESH_SECONDS=300.0 等）；「60s 负缓存 + 300s 正缓存」短负长正配对在
  issues_center.py 与 vcs/api_client.py（_REF_404_TTL 夹取 [60,300]）已有两处
  同型先例，本缓存同构沿用同配对。

- `_ISSUE_BODY_FAIL_CACHE` TTL `60`（同文件，失败负缓存，env
  `GRAPE_ISSUE_TARGET_FAIL_CACHE_S` 可覆盖）：
  仓内负缓存 TTL 60s 众数（36 处），最直接同型先例 `vcs/api_client.py` 上游 404
  负缓存 _REF_404_TTL_DEFAULT=60（夹取 [60,300]，语义一致：TTL 内不再打上游、
  窗口后自动重探）；另 `issues_center.py` _ATTRIBUTION_NEG_TTL_SEC=60.0、
  `_OPEN_TITLE_TTL_SECONDS`=60 同值。

- `_issue_body_auth_timeout()` 默认 `5`（同文件，换券热路径正文读超时，env
  `GRAPE_ISSUE_TARGET_AUTH_TIMEOUT_S` 可覆盖）：
  与 httpx 库默认读超时一致（0.28.1 默认全档 5s，
  https://www.python-httpx.org/advanced/timeouts/；本机实测 5.0）——即「不显式
  设超时时的库默认行为」，热路径显式钉住库默认值而非继承派发档 30s。

- `resolve_dispatch_context` / `_declared_target` 默认参数 `issue_fetch_timeout=30`
  → `_ISSUE_FETCH_TIMEOUT`（同文件，派发路径正文读兜底超时，env
  `GRAPE_ISSUE_FETCH_TIMEOUT_S` 可覆盖）：
  仓内 issue 读超时 30s 众数（53 处），最直接同型先例为本仓既有 issue 读链路：
  `vcs/api_client.py` get_issue timeout=30.0、CREATE_ISSUE_HTTP_TIMEOUT=30、
  `event_pipeline.py` `_vcs_get_issue` timeout=30.0——同为「派发路径读 Issue 正文」
  场景，同档取同值。env 保留为线上 P95 实测后的收敛出口（不改代码）。
