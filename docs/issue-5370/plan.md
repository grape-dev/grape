# Issue #5370 — 实现方案与任务拆解

## 设计决策

| 决策 | 选择 | 理由 |
|---|---|---|
| 修复层次 | A：改写安装器 wrapper 的 `KERNEL_DATA_DIR` 行 | 改动面最小；env 语义不变（未注入 → 宿主机目录）；B（自建 shim）需复刻 `PLUGIN_ENV`/`OPENCODE_MODE`/`OPENCODE_CONFIG`/`KERNEL_CONFIG_DIR`/AK-SK，缺项即模型/网络故障 |
| 单一实现载体 | 独立 `scripts/codearts_cli_data_provision.sh`（函数 + 直接执行入口） | install/start/ExecStartPre 三处 `. source` 同一函数；被 source 时只定义函数（`BASH_SOURCE != $0`），直接执行时跑一轮并返回状态 |
| 改写方式 | 逐行解析、只替换 `KERNEL_DATA_DIR=<RHS>` 的 RHS，保留缩进与 `export` 前缀；重定向覆盖写保留 inode/权限 | 正则全文替换会误伤其它行；`mv` 会丢 0755 执行位 |
| 合规判据 | RHS 含 `${KERNEL_DATA_DIR:-` | 与 Python 探针同口径；默认值语义即「平台注入优先、未注入行为不变」 |
| 零产出判定位置 | worker 执行节点（`agent.py`）算证据，随 `complete` 上报 `write_denied` | 工作区在 worker 本机，服务端无法 `git status`（远端 worker 跨机）；旧服务端忽略未知字段，向后兼容 |
| 零产出终态 | `failed` + `exit_code=1` + 错误码 `CODEARTS_WRITE_DENIED` / 原因码 `codearts_write_denied` | 与 #4440 `CODING_DELIVERY_UNVERIFIED` 同族 fail-closed；非 completed 时自动推进/回帖/后端成功态全部不触发 |
| 活跃豁免 | 目录名 ∈ queued/dispatched/running 的 task_id | 长时间不写盘的活跃任务也不会被 TTL 回收 |
| 清理失败语义 | 只告警，不计入 `cleanup_failed` | 第三方目录清理失败不得把节点摘流（`cleanup_failed` 会阻断派发） |

## 关键实现点

1. **改写幂等**：首轮改写前留 `*.pre-5370.bak`（不覆盖既有备份），改写后自检 state；
   第二轮直接 `ok: wrapper already uses default-value semantics` 且不触碰文件 mtime。
2. **生成脚本同源**：`install-worker.sh` 内嵌生成 `$INSTALL_DIR/start-worker.sh`（生产
   nohup 路径），该 heredoc 也插入同一调用——否则只改仓库里的 `scripts/start-worker.sh`
   模板覆盖不到真实启动链路。
3. **worker 包清单**：`src/kernel/worker_package.py::MANIFEST` 显式列文件（不整目录引入
   scripts），漏列则设备侧 `-f` 判断失败 → 只告警跳过，失去自愈能力，故随包下发该脚本。
4. **git 证据三判据**：`status --porcelain` 非空 / 本次执行窗口内 commit（commit 时间戳
   比较，不用 `git log --since`——未来时间戳会被 git 归一为 now）/ `HEAD --not --remotes`。
5. **回滚开关**：`CODEARTS_PER_TASK_DATA=0` → `agent.py` 不注入 per-task 目录、
   provisioning no-op；wrapper 已是默认值语义时与修复前行为一致。

## 任务拆解（全部完成）

| # | 任务 | 文件 |
|---|---|---|
| 1 | 幂等改写脚本 + 自检 | `scripts/codearts_cli_data_provision.sh` |
| 2 | 安装期接入 | `scripts/install-worker.sh`（5.8b + 生成脚本 heredoc） |
| 3 | 启动期接入 | `scripts/start-worker.sh`、`start-worker.sh`、`scripts/grape-systemd-run.sh`（生产模板链）、`deploy/systemd/grape-worker-server.service` |
| 4 | 随包下发 | `src/kernel/worker_package.py` |
| 5 | 运行态探针 + 指标 + 开关 | `src/domains/runtime/engine/codearts.py` |
| 6 | 任务启动校验 + 零产出上报 | `src/domains/runtime/engine/agent.py` |
| 7 | 证据判定 + 错误码/文案 | `src/domains/runtime/engine/delivery_verify.py` |
| 8 | 透传链 | `client.py` / `worker_report_queue.py` / `routes/runtime.py` |
| 9 | 双路径终态降级 | `service.complete_task` / `direct_executor` |
| 10 | 残留回收 + 指标 | `src/domains/runtime/engine/cleanup.py` |
| 11 | 告警 | `deploy/alerts.yml` |
| 12 | 单测 | `tests/runtime/test_issue_5370_*.py`（49 例）

## PR #2856 复审整改（QA Required/Optional）

| 项 | 整改 |
|---|---|
| F1（Required）生产模板启动链未自愈 | `scripts/grape-systemd-run.sh` worker 分支在 exec `start-worker.py` 前复用同一 provisioning 函数（单一实现不变），并补启动链顺序断言 |
| F2（Required）三套新增回归未入 CI | `.github/workflows/lint.yml` 增加 pytest step 登记三套件 + 静态断言守卫 |
| Optional 两个根因互相抑制 | `complete_task` 不再以 `not _dv_failed` 为前提，`CODEARTS_WRITE_DENIED` 与 `CODING_DELIVERY_UNVERIFIED` 错误项并存，事件 result 同时带两条原因 |
| Optional 空引擎误判风险 | `detect_codearts_write_denied` 要求**显式** codearts 引擎（空/未知引擎零行为改动），补空引擎用例 |
| Optional wrapper 覆盖写非原子 | 改为 `chmod --reference` + `mv` 原子替换；自检失败自动回滚备份 |
| Optional 任务标注只写不读 | 探针命中时同时落 `agent_tasks.errors`（`codearts_data_dir_overridden` 结构化条目） |
| F3（🔴 告警）文案标记分类 | 见 PR 复审回帖：CLI NDJSON 解析器当前不产出结构化权限事件（未知类型被归为 `other`），拒绝写标记是唯一可用证据；已提供 env 覆盖 + git 文件系统证据 + 引擎门禁三重收敛，建议后续按 CLI 结构化事件单列跟进 | |

## 验证

```bash
python3 -m pytest tests/runtime/test_issue_5370_codearts_wrapper_provision.py \
  tests/runtime/test_issue_5370_write_denied.py \
  tests/runtime/test_issue_5370_codearts_sweep.py -q
make lint && python3 scripts/check-arch.py
```

灰度（Issue Spec）：单台 3~5 个 coding 任务 → per-task `opencode.db` 出现且 mtime 更新、
宿主机 `opencode.db` 不再随任务变化、任务产生实际改动、dispose 后目录删除、启动耗时增量
< 5s；随后人为回落到无条件 export 验证 `codearts_data_dir_overridden` 日志与指标 +1。
