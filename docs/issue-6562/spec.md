# Issue #6562 — 认证就绪信号与执行模式无关（Spec 摘要）

> 权威 Spec 见 Issue #6562 评论（运行域 Agent 发布、设备专用流水线复核，评级 ready）。
> 本文件记录实现落地的规格摘要与代码落点。

## 缺陷

运行时环境装配层有两种认证通道，但「是否已认证」没有统一信号：

- 直连（env 直注入）模式用 `GRAPE_SESSION_TOKEN` 表达凭据；
- worker/aishell（dsh）模式把 token 落成 0600 文件后只暴露 `GRAPE_AUTH_FILE`，
  子进程里 `GRAPE_SESSION_TOKEN` 被 dsh 的 `scrubbedParentEnv()`
  （`/KEY|PASSWORD|SECRET|TOKEN/i`）洗掉。

按单一变量名判断「已认证」的消费者在 worker 模式读到空值 → 误判未认证 → 中止任务。

## 修复

统一输出非敏感就绪标记 `GRAPE_AUTH_READY=1`（不含 token 值）：

| 层 | 落点 | 做法 |
|---|---|---|
| worker/aishell | `aishell_acp.py::prepare_env` | token 落盘并设置 `GRAPE_AUTH_FILE`；无会话凭据时不落盘 |
| 就绪通道 | 云沙箱路径不调 `prepare_env` → 通道按后端能力位 `auth_file_channel` 派生，scrub 后端在此路径 fail-closed 不发布 | 防止 dsh 系后端进云路径时据箱内 token 置位 |
| 就绪发布 | `executor.py::_publish_auth_ready`（唯一发布点；本机 ACP、旧 CLI、云沙箱 ACP、云沙箱 NDJSON 四条装配入口共同调用） | 先撤销预置的 `GRAPE_AUTH_READY/GRAPE_AUTH_FILE`，文件通道只认 `prepare_env` **返回值**（不回读 env）；落盘失败（`None`/抛异常）不置位；直连分支同时撤销 ambient `GRAPE_AUTH_FILE` |
| 模式无关契约 | `executor.py::_apply_runtime_env_contract` | 不再推导就绪标记（判据唯一化，避免三处实现语义分叉） |
| 凭据可信判据 | `executor.py::_auth_file_usable` | 命名 `.grape-sess-*.tok`（兼容旧 fallback `grape-sess-*.tok`）、0600、owner 可读、非空、位于任务 cwd 或系统临时目录；`/etc/passwd`、0644、0000、零字节、跨目录均拒绝 |
| 观测 | `observability::record_runtime_auth_ready` | `grape_runtime_auth_ready_total` 计数：backend/agent_type/channel/reason（ok/no_token/file_not_returned/file_unusable） |
| 子进程放行 | `executor.py::_ACP_CONTEXT_ENV_KEYS` | 登记 `GRAPE_AUTH_READY`（前缀谓词已覆盖，显式枚举供源级守卫锁定），防白名单裁剪 |
| 测试 | `tests/runtime/test_issue_6562_auth_ready.py` | 覆盖唯一发布点、双模式一致、落盘失败撤销预置 READY、任意文件/组可读/跨 cwd 拒绝、旧 CLI 入口分支、ACP 白名单；套件自带 ambient env 隔离，不依赖执行机环境；已登记 `lint.yml` 清单 |

> 语义：`GRAPE_AUTH_READY=1` 表示「本次任务已注入凭据」，**不保证凭据可用**（可能过期/
> 被回收）。消费者仍需以 CLI 调用结果兜底；需要三态时按「变量名是否在 + READY 值 + CLI 结果」判断。

> 消费者跟进：仓库内技能若仍按 `$GRAPE_SESSION_TOKEN` 单键判断（如
> `openspec-pr-reviewer`），需同步改为「`GRAPE_AUTH_READY` 或 token 任一存在即可」；
> 该改动在技能包侧发布，不随本 PR 进入运行时。

## 验收对照

| 验收项 | 本次覆盖 |
|---|---|
| 两模式任务内 `printenv GRAPE_AUTH_READY` 均为 `1` | 两种通道各自装配后均置 `1` |
| worker 模式 `GRAPE_SESSION_TOKEN` 仍为空（不回注 token 明文） | token 通道语义不变，dsh scrub 照常生效 |
| 无凭据任务不存在该标记 | 两凭据皆无时不设置 |
| 现有测试全部通过 | 现有 env/契约用例回归通过（环境库 schema 缺失导致的 3905 用例失败与本改动无关） |

## 消费者侧（最终形态）：官方技能三态改造，不再有桥

**不把 token 注回子进程 env**——那等于绕过引擎的 scrub（dsh `dsh-subprocess`
`SENSITIVE_ENV_PATTERN`），把凭据重新暴露到进程树/日志/模型上下文，属安全边界回退。
最终做法是平台自己改官方技能包（`GRAPE_AUTH_READY` / `GRAPE_SESSION_TOKEN` / `GRAPE_AUTH_FILE`
三态，任一成立即已认证），`grape` CLI 本来就优先读 `GRAPE_AUTH_FILE`（`grape_cli/config.py`）。

实测改造面（以 grape-skills 仓 dev 分支全量 102 个 SKILL.md 为准）：**硬门禁 8 处 /
7 个文件**——`qa-cli`（SKILL.md 的 bash + pwsh 两段、`scripts/post_pr_report.sh` 发布前判据）、
`article-qa`（SKILL.md + `references/article-qa-runbook.md`）、`pr`、`cloud-deploy`、
`domain-deploy` 的表格门；`implementation` 的“通过标准/失败动作”同步为三态；
`vod-cli` 本就三通道。另有 `org-repo-analyzer` 三处 `Bearer $GRAPE_SESSION_TOKEN` 直连
改为 `curl -K -`（token 不进 argv）。其余包只有文档措辞与自检 echo 行需要统一
（14 个 echo-only 包、41 个 md 措辞），不涉及门禁逻辑。

生产 14 天佐证：`qa-cli`/`org-repo-analyzer` 在 scrub 引擎（aishell-dsh 413 / dsh 8）
上共 ~421 单受影响；opencode/hermes 3,625 单本不受影响；全库“前置检查未通过”103 条里
与 token 相关的为 0（其余是 `GITCODE_REPORTS_TOKEN`、华为云 AK/SK 等别的凭据门）。

<details><summary>历史方案（v2/v3，已整体删除，仅存档教训；<b>不可照此实现</b>）</summary>

**这一段是过去时，代码均已删除**（`env_bridge.py`、dsh cordis 插件、aishell `--patch` 接线、pwsh 壳、`scripts/env_contract_probe.py`），
保留是为了记住三条教训：

1. **当时的中间态**：只输出 `GRAPE_AUTH_READY`（诊断信号）不足以救消费者——当时官方技能包的前置门直接读
   `GRAPE_SESSION_TOKEN`（宽估计“至少 8 个”无名单；实际会 `exit 1` 的硬门是 4 个文件 / 3 个逻辑门）。
2. **被否决的兼容层**：`install_sh_bridge()` 把同一 token 以不命中 `/KEY|PASSWORD|SECRET|TOKEN/i` 的
   `GRAPE_TASK_CAP` 注入，再经 `BASH_ENV` 还原旧变量名。它等价于「换一个不会被按名掩码/检测的名字，把
   token 明文还给任务内所有子进程」——**按名脱敏、泄漏扫描、审计全部失效**，属安全边界回退，已删除。
   附带教训：`ENV` 对**非交互** `sh` 根本不生效（POSIX 只在交互式 shell 展开），当时 spec 把它记成
   「sh 兜底」是错的；`BASH_ENV` 槽位还会与任务级 env 文件（#3424）争用。
3. **现行终态**（见上文正文）：`GRAPE_AUTH_FILE` + `GRAPE_AUTH_READY` 双契约，token 不进任何子进程 env；
   官方技能按三态判断（`grape-skills` MR #2265 + 平台仓 `.grape/skills` 快照同批改）。

</details>

派发准入（202612120001）：`agent_runtimes` 补 `env_visibility/env_probe_verdict/env_probed_at`；
**生产者已接上**——`executor._check_auth_env_contract` 把最近一次契约结论写
`${GRAPE_WORKER_CONFIG_DIR:-~/.grape}/env_visibility/latest.json`，`engine/client.py::register`
随注册上报（对象级可选字段）；`claim` 前判闸门——**只有显式 fail 且在 24h 内才拦**，
未上报/unknown/过期一律放行（老 worker 零回归）。三条细化口径（本轮自查补）：
- **无凭据任务一律 unknown**：父 env 没有 token（没签发凭据）时，即使该 backend 自报
  文件通道也判 unknown——否则连续 3 个无凭据任务（chat/静态分析）累计成 fail，把整机
  隔离 24h，正好复现 #6562 的反向故障；
- **过期按探针时间算**：`env_probed_at` 取上报里探针自己的 `at`，不用注册时间。否则被
  隔离的 worker 靠心跳不断刷新新鲜度 → 领不到任务 → 产生不了新结论 → 永久隔离；
- **单次失败降级**：同一 backend 连续 3 次 fail 才上报 fail（per-backend 分文件）。

**范围**：worker 模式 shell 内 `GRAPE_SESSION_TOKEN` **保持为空**（引擎 scrub 是正确行为），
凭据只经 `GRAPE_AUTH_FILE`（0600）到达；消费者按三态判断。安全边界依赖任务级 `tk_`
（短命、绑 task/repo/agent_type、结束吊销）与审计/泄漏检测（本 PR 含 leak→revoke→audit）。

## 落地清单（最终，2026-12-13）

| 件 | 落点 | 状态 |
|---|---|---|
| 就绪信号 | `agents/executor.py::_publish_auth_ready`（`GRAPE_AUTH_READY`，唯一发布点） | 单测 |
| 凭据可用性 | `_auth_file_usable`：`.grape-sess-*.tok`、0600、owner 可读、非空、cwd/tmp | 单测 |
| 能力位 | `scrubs_parent_env` / `auth_file_channel`（dsh、aishell-dsh），云沙箱 fail-closed | 单测 |
| 观测 | `grape_runtime_auth_ready_total{backend,channel,reason}` | 单测 |
| 派发闸门 | `202612120001` 三列 + **生产者**（契约结论落盘 → 注册上报）+ `claim` 判定 | 单测（可达，默认只拦显式 fail） |
| 泄漏/审计 | `auth_sdk/leak_guard.py`（命中即吊销 + 写审计）、`audit.py`；`scan_task_output` 在 **worker `complete_task` / 自报完成 / late self-report / 冲正覆盖** 四条终态落库路径都调用（冲正路径在提交并释放锁之后扫描）；审计事件含 issue / extend / revoke / rotate / leak；mgmt 原语（`delete_by_sha` / `audit_append` / `list_expiring_for_keys`）已登记 GSB | 单测 |
| 续期 | `scheduler.py` 滑动续期（10min 一轮，只改 `expires_at` 不轮换值）；**取数先取 running/dispatched 集合，再按这批 key 问 `session_token_list_expiring_for_keys` 谁将到期**（分块 200）；只延长 `revoked_at=0` 且**未过期**的行；轮换同时打 `revoked_at`，唯一键降级覆盖/插入把 `revoked_at` 归零；**默认 TTL 仍 6h 不变**，建议线上配 `GRAPE_SESSION_TOKEN_TTL_SECONDS=3600`（依据见下方 `<undecided>`） | 单测 |
| 技能改造 | `qa-cli` 两行门禁三态、`org-repo-analyzer` 直连改 `curl -K -`：均在 **grape-skills 源仓（MR #2265）**交付，本 PR 不含镜像技能快照；平台仓只改独有技能 `production-architecture-guardian` | 脚本自测 |
| 已删除 | 别名桥 / dsh 插件 / aishell 接线 / pwsh 壳 / 探针（不再绕过引擎 scrub） | — |

### 发布验收（worker 包上线后按序做）

1. 单台灰度：`start-worker.sh` 启动 → 任务 env 里 `GRAPE_AUTH_READY=1`、`GRAPE_AUTH_FILE`
   指向本任务 cwd 下的 `.grape-sess-*.tok`（0600）；**`GRAPE_SESSION_TOKEN` 为空是预期**。
2. bash 任务：技能前置门（三态）不再中止，`[ -r "$GRAPE_AUTH_FILE" ]` 可读；
   `printenv GRAPE_SESSION_TOKEN` 为空；场景自定义变量仍在。
3. pwsh 任务（Linux/Windows）：`(Get-Content $env:GRAPE_AUTH_FILE)` 有值；
   `$env:GRAPE_SESSION_TOKEN` 为空。Windows 无需任何补丁脚本/壳。
4. aishell 任务：同 2（引擎池里挑一条 aishell-dsh）。
5. 观测：`grape_runtime_auth_ready_total{channel="file"}` 增长；
   `env_visibility/<backend>.json` 出现且 `verdict=ok`。
6. 全量：`grape_runtime_auth_ready_total{channel="file"}` 覆盖正常，无 `file_not_returned` 突增。

## 运行参数（都有默认值，部署按需覆盖）

| 环境变量 | 默认 | 作用 | 代码位置 |
|---|---|---|---|
| `GRAPE_SESSION_TOKEN_TTL_SECONDS` | 21600（6h） | 会话 token TTL；建议部署配 3600 | `src/kernel/auth_sdk/auth_token.py` |
| `GRAPE_ENV_VIS_FAIL_STREAK` | 3 | 连续 fail 达到几次才升级为隔离 | `src/domains/runtime/agents/executor.py` |
| `GRAPE_ENV_VIS_FAIL_TTL_SECONDS` | 86400（24h） | 隔离保持窗口，超时自动放行 | `src/domains/runtime/engine/service.py` |
| `GRAPE_ENV_VIS_BLOCK_LOG_SECONDS` | 600 | 被拦 runtime 告警节流 | `src/domains/runtime/engine/service.py` |
| `GRAPE_TOKEN_EXTEND_INTERVAL_SECONDS` | 600 | 运行中任务续期间隔（只改 expires_at，不轮换）；同时是续期窗口的基准（窗口 = 2×该值） | `scheduler.py` / `service.py` |
| `GRAPE_ENV_VIS_GATE` | 未设置（开） | 置 `off` 整体关闭闸门（应急开关） | `src/domains/runtime/engine/service.py` |

防御性上限/内部常量（**非性能调优值**，取值理由见右列）：

| 常量 | 值 | 理由 | 位置 |
|---|---|---|---|
| `_ENV_VIS_MAX_KEYS` | 40 | 探针只上报「判据字段 + 少量候选键名」，40 足够覆盖；超出属异常载荷 | `routes/runtime.py` |
| `_ENV_VIS_MAX_STR` | 200 | 单键名/URL 量级；防止伪造上报把一行 JSON 撑爆 | `routes/runtime.py` |
| `_ENV_VIS_MAX_ITEMS`=20 / `_ENV_VIS_MAX_ITEM_LEN`=60 | 20 / 60 | 列表型值的条目数与单条长度 clamp（同族内层防御，主闸门仍是 `_ENV_VIS_MAX_KEYS`/`_ENV_VIS_MAX_STR`） | `routes/runtime.py` |
| 节流表上限 | 2048 | 被拦 runtime 的内存表防御上限（每台一条，2048 远超机器总量）；超出按最旧淘汰 | `engine/service.py` |
| 续期运行集合分块 | 200 | SQL 变量上限 999 的安全分块；与并发量无关 | `engine/service.py` |
| 续期窗口倍数 | 2 | **窗口 = 2×调度间隔（默认 20min）**，不是 TTL 倍数：按 TTL 倍数会让所有运行中会话每轮都命中，把续期 UPDATE 与 extend 审计放大（6h 会话约 36 行/会话/任务） | `engine/service.py` |
| 旧 `list_expiring` limit | 2000 | 旧全局排序接口的遗留上限，新续期路径不再使用（已改为运行集合驱动） | `mgmt/public` |
| 续期窗口取数 limit=500 | 500 | 旧签名兼容参数，当前实现不再用它截断 | `engine/service.py` |
| 撤销宽限 `SESSION_TOKEN_REVOKE_GRACE` | 180s | A2A 收尾所需上限（完成回调通常在秒级）；同时是「短于正常 TTL」的撤销判据 | `kernel/auth_sdk/auth_token.py` |

**待实测（`<undecided>`，上线前用生产数据定值）**：
- `GRAPE_SESSION_TOKEN_TTL_SECONDS` 线上取值：spec 建议 3600 依据「p99=45min、max=240min」，
  但该分布尚无签发→终态测量出处，属 `<undecided: 需要生产会话时长分布>`。
- 续期轮次耗时与分布式锁 ttl=900：需要「500/轮逐条 UPDATE」的实测延迟，
  以及并发会话峰值，属 `<undecided: 需要单轮耗时与并发峰值测量>`。
- `GRAPE_ENV_VIS_FAIL_TTL_SECONDS` 24h：需要 env 探针失败恢复时间分布；
  代码注释已删除「与 runtime 隔离时长同口径」的自指说法，但仍无实测出处，
  属 `<undecided: 需要探针失败恢复时间分布>`。

闸门语义：只有**显式 `fail` 且 24h 内**、且认领是**广播派发**时才拦；`unknown`、探针过期、
查无行、`runtime_id=0`、定向/bound（`expected_task_id` / `expected_event_seq` /
`deterministic_only`）一律放行；列缺失（未迁移旧库）一次失败即休眠 fail-open，瞬时数据库
异常只放行不闭锁。

## 观测覆盖（A13 口径）

- **Metrics**：`grape_runtime_auth_ready_total`、`grape_session_token_leaks_total`
  两条 Counter 已登记（`domains/insight/observability`）；闸门拦截只打结构化 WARNING，
  没新增 Counter。
- **Logs**：注册/闸门/续期/吊销均有结构化日志（`log_audit` + WARNING 节流）。
- **Traces**：`task.finish` span 由 `complete_task` 起（既有 `start_task_span`），覆盖任务终态；
  **claim / 续期 sweep 未新增 span**，沿用既有 Tempo 初始化，不在本方案新增埋点。
- **Profile**：无新增。

因此 A13 的结论是「已覆盖 Metrics/Logs，Traces 复用既有终态 span，claim/sweep 明确不埋点」，
不是「全链路可观测」。需要 claim/sweep 级 trace 时应另立观测任务。

## 范围外

- **接管（takeover）会话**：接管脚本按白名单生成 env 并自行设置 `GRAPE_AUTH_FILE`，不走上述四条装配入口，因此本发布点覆盖不到；该场景的消费者须以 CLI 实际结果兜底。

- 不改变现有 token 落盘通道语义；
- 不新增 `grape auth status` 子命令。
