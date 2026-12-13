# Issue #6562 — 实现方案

## 信号选择

用一个**非敏感布尔就绪标记** `GRAPE_AUTH_READY=1` 统一表达「本任务已具备认证凭据」。
键名不含 `KEY/PASSWORD/SECRET/TOKEN`，不命中 dsh 的 `scrubbedParentEnv()` 正则，
子进程（bash 工具）可见；消费者无需判断用哪种通道拿到凭据。

不设置即「无凭据」，不输出 `0`/`false`——避免「变量存在但值假」与「变量缺失」两种语义
并存，消费者只需判断存在性与值 `1`。

## 装配入口与发布点

1. `aishell_acp.py::prepare_env`：token 成功落盘并写入 `GRAPE_AUTH_FILE`，返回落盘路径；
   自身**不**发布就绪标记（落盘是它的职责，就绪是装配层的事实）。
2. `executor.py::_publish_auth_ready`：**唯一发布点**，四个装配入口共用——本机 ACP
   `_stream_acp`、旧 CLI `_stream_agent_impl`（都在 `prepare_env` 之后调用），以及
   `_run_cloud_sandbox` 内云沙箱 ACP（`_acp_envs` 装配完）与云沙箱 NDJSON（`_safe_env`
   合并完）两处；云沙箱路径不调 `prepare_env`，通道由**后端能力位**派生（`auth_file_channel`）：会 scrub
   父 env 的后端在本路径 fail-closed（`file_not_returned`，不发布），直连系后端走 env 通道。语义是
   「先撤销、再推导」，不是 `setdefault`：

   - 先撤销外部预置/上一任务残留的 `GRAPE_AUTH_READY`；直连分支同时撤销 ambient
     `GRAPE_AUTH_FILE`——预置值一律不作为就绪依据；
   - 文件通道后端（`auth_file_channel`，dsh 子进程 scrub token）：只认 `prepare_env`
     **返回值**给出的落盘路径，不回读 env；
   - 直连模式：只认本任务的 `GRAPE_SESSION_TOKEN`；
   - 落盘失败（返回 `None` / 抛异常）、无凭据 → 不设置。

3. `executor.py::_apply_runtime_env_contract`：**不推导、不置位** `GRAPE_AUTH_READY`，
   只做模式无关的契约补齐（含 `_ACP_CONTEXT_ENV_KEYS` 放行登记）。

就绪标记随凭据真正可用而发布：写文件失败时子进程拿不到任何凭据，报就绪等于让消费者
误判已认证，故宁可缺标记不可虚报。

## 子进程放行

`_build_acp_envs` 的上下文放行由 `is_acp_context_env` 前缀谓词（`REPO_*`/`GRAPE_*` 且无
敏感后缀）覆盖 `GRAPE_AUTH_READY`；同时在 `_ACP_CONTEXT_ENV_KEYS` 显式枚举，供源级守卫
锁定该键不被后续白名单裁剪回退。

## 派发准入（执行侧实测 → 服务端闸门）

- 生产者：`_check_auth_env_contract` 判定后按 **backend 分文件**落盘
  `${GRAPE_WORKER_CONFIG_DIR:-~/.grape}/env_visibility/<backend>.json`（含 `verdict`、
  `consecutive_fails`、探针时间 `at`），同目录再写一份 `latest.json` 供老客户端回落。
- 判定口径（先算最终 verdict 再一次性落盘）：
  - 通道成立 + `READY=1` → `ok`；
  - **本任务没签发凭据**（父 env 无 token）→ `unknown`（即使后端自报文件通道）；
  - 声明了文件通道、凭据签发了但文件不可用 → `fail`，且同一 backend **连续 3 次**才上报 fail，
    前两次降 `unknown`（防一次落盘抖动隔离整机）；
  - 有文件但 READY 未发布 → `unknown`（发布点异常，不据此隔离）。
- 上报：worker 注册时把本 runtime 的结论放进 `runtimes[].env_visibility`；服务端
  `routes/runtime.py` 写 `agent_runtimes.env_visibility/env_probe_verdict/env_probed_at`，
  `env_probed_at` 取上报里探针自己的 `at`（**不用注册时间**，否则心跳会替被隔离的机器续命）。
- 闸门：`service._env_visibility_allows` 在 `claim` 前判，**只有显式 fail 且 24h 内**才拦；
  未上报/unknown/过期/查无行/无 runtime 一律放行（老 worker 零回归）。
  **显式定向认领（`expected_task_id` 非空）不受闸门影响**——许可链/交棒链拦掉只会卡 24h。
  回滚开关 `GRAPE_ENV_VIS_GATE=off`。
- 迁移：`202612120001` 补三列（存量库；新库由 `schema_ddl._AGENT_RUNTIMES_DDL` 直接带列）。

## 令牌生命周期（与本方案同版，构成能力边界）

- 续期：`extend_session_token` 只推 `expires_at`、不轮换值；scheduler 每 10 分钟一轮
  （分布式锁 900s）。**取数先取 `running/dispatched` 任务集合，再按这批 key 问
  `session_token_list_expiring_for_keys` 哪些即将到期**（分块 200）；不再用全局
  `list_expiring` 排序后截断——那样已结束未 purge 的令牌会占住队首。续期只延长
  `revoked_at=0` **且未过期**的行：被 revoke 或轮换缩短到 now 的行一律不复活。
  `GRAPE_SESSION_TOKEN_TTL_SECONDS` 默认仍 6h。
- 轮换：`session_token_rotate` 作废旧行时**同时打 `revoked_at`**（只缩短 `expires_at`
  会被续期推回未来）；唯一键降级覆盖与 `session_token_insert` 降级都把 `revoked_at`
  归零，避免重派后的新令牌永久不进续期集合。
- 泄漏：`leak_guard.scan_task_output` 在**四条终态落库路径**都扫——worker `complete_task`、
  自报完成、late self-report、冲正覆盖（`overwrite_task_result`，扫描在提交并释放锁之后）；
  命中即按 sha 删单枚 token，并按名脱敏后写审计。
- 审计：`audit_session_token_event` 写通用 `audit_logs`（event_type + detail + 哈希链），
  记 issue / extend / revoke / rotate / leak；不落明文。

## 消费者侧（另一个仓）

官方技能按三态判断（`GRAPE_AUTH_READY=1` / token 非空 / `GRAPE_AUTH_FILE` 可读且非空），
token 为空不算失败。**镜像技能只在 `grape-skills` 源仓改**（平台仓 `.grape/skills/**`
是 `sync_skills.sh` 整目录覆盖的同步快照，改它活不过一次同步）；平台仓独有技能
（全部分支都搜不到，如 `production-architecture-guardian`）才在本仓改。
发布仍需 OBS 重打包（`skill` 行版本 + 场景节点 `skill_id`）。

## 测试

`tests/runtime/test_issue_6562_auth_ready.py`：

- 直连：`GRAPE_SESSION_TOKEN` → `1`，且原 token 值不变；
- worker：仅 `GRAPE_AUTH_FILE`（文件存在）→ `1`；悬空/皆无 → 不设置；
- 文件通道后端（`file_channel`）：只认 `prepare_env` 返回值，不回读 env；
- `prepare_env`：有 token 落盘并下发 `GRAPE_AUTH_FILE`；无 token 返回 `None`；
- 双模式经各自路径后 `GRAPE_AUTH_READY` 一致为 `1`，worker 侧 token 被 scrub 后仍就绪；
- 落盘失败（cwd 不可用）：子进程 env 有 token、无 `GRAPE_AUTH_FILE` → 不置 `GRAPE_AUTH_READY`；
- 标记经 `is_acp_context_env` 与 `_build_acp_envs` 放行。
