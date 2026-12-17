# Issue #5291 方案设计

## 1. 拒绝日志聚合（`src/domains/runtime/task_access.py`）

`_deny()` 里把无条件 `log.warning(...)` 换成 `_log_denied(task_id, credential_id, reason)`。

- **窗口**：`DENY_LOG_WINDOW_SEC = 60.0`，`time.monotonic()` 计时。墙钟跳变（NTP 校时、
  容器时钟漂移）不改变窗口边界，窗口长度在任何时刻都是真实的 60s。
- **键**：`(task_id, credential_id, reason)`。三者都是拒绝事实本身的维度：同任务同凭据
  同原因的重复拒绝才是要折叠的那一条；换任务、换凭据、换原因各自独立成行。
- **窗内语义**：首条输出原文
  `runtime task access denied: task=… credential_id=… reason=…`（与现状逐字一致，
  既有面板/测试/取证脚本无需改口径）；其后仅 `count += 1`。
- **收尾行**：窗口翻转（下一次同键拒绝发现已过期）、单键计数达 `DENY_LOG_FLUSH_COUNT
  = 1000`、缓存淘汰三种时点补一条
  `runtime task access denied (aggregated): task=… credential_id=… reason=… count=N
  window=60s first=… last=…`。`count` 是该窗口内的拒绝总次数，含已输出的首条。
- **稀疏不翻倍**：只有 `count > 1`（确实被折叠过）的窗口才补收尾行。每窗只被拒一次的
  键保持「一次拒绝一行原文」，聚合不引入额外日志量。
- **有界**：`DENY_LOG_MAX_KEYS = 1024`，按最近触达（LRU）淘汰，淘汰时对该键补收尾行，
  保证计数不因淘汰丢失。键里的 task_id 来自请求，必须封顶防内存放大。
- **锁**：复用模块既有 `_LOCK`，不新增第二把全局锁。状态更新在锁内完成，日志在锁外
  发出——日志 handler 的 I/O 不进临界区，拒绝路径不被日志后端拖慢。
- **指标不动**：`_inc_denied(reason)` 仍在 `_deny()` 里逐次调用，`grape_runtime_task_
  access_denied_total{reason}` 语义不变（拒绝次数，不是日志行数）。
- **可测**：窗口时钟经 `_mono()` 单点获取，测试替换该函数即可确定性驱动窗口翻转，
  不需要 sleep。

## 2. ops 错误日志按指纹分组（`src/domains/insight/routes/dashboard.py`）

`get_error_logs` 的三段解析（新 JSON 日志 / 旧文本日志 / worker 日志）保留，改动只在
取数上限与出参整形：

- **深读因子**：解析器的停止条件从 `limit` 提到 `_ERRLOG_COLLECT_FACTOR × limit`
  （封顶 `_ERRLOG_COLLECT_MAX = 5000`）。分组要有意义，必须先把被洪泛挡在窗口外的
  条目读进来；否则折叠只减少行数，救不回被挤掉的告警。
- **指纹**：消息小写化后把可变段替换成占位符——时间戳 → `<ts>`、UUID → `<uuid>`、
  7 位以上十六进制串（sha/请求 id）→ `<hex>`、数字串 → `<n>`；折叠空白后取 sha1 前
  12 位作组键。组键 = `(source, level, fingerprint)`：主控与各 worker、ERROR 与
  WARNING 各自成组，避免把不同来源的同类文案混成一行。
- **组行**：样例取组内第一条被解析到的条目（日志按尾部倒序读，即组内最新的那条），
  原样保留其全部字段；新增 `count`（组内条数）、`first_ts`（组内最早时间戳）
  与 `last_ts`（样例时间戳）。
- **组数上限**：`_ERRLOG_MAX_GROUPS = 200`。倒序扫描时先出现的组是最新的组，达到上限后
  不再建新组，其余条目原样透传（不加 `count`）。封顶限的是分组状态的内存与响应规模，
  不是告警条数——丢条目会让面板重新读不到真实告警，而 `limit` 已经负责条数截断。
- **兼容**：`entries` 元素原有字段不变，分组只加字段；外框新增 `raw_count`（分组前
  的原始条数），`count` 维持「返回行数」原语义，前端零改动即可继续工作。

## 3. 测试 seam

- 切片一：`task_access._deny` 是本切片的公开行为边界——同一函数调用 N 次，断言
  「警告条数 / 指标调用次数 / 聚合行内容」，不测内部字典结构（除有界性断言需要
  读取键数）。
- 切片二：`/api/dashboard/ops/error-logs` 端到端——用临时 LOG_DIR 造日志文件，
  TestClient 取一次响应，断言洪泛折叠、窗口外告警可见。不单独测指纹函数。

## 4. 回归

- `tests/runtime/test_issue_4422_task_env_access.py`（拒绝仍落含 reason 的 WARNING）
- `tests/runtime/test_task_state_404_terminal.py`（`_deny` 的 404 body 不变）
- `tests/insight/test_issue_410_dashboard_ops_auth.py`（ops 端点鉴权与结构）