# Issue #6187 — 方案设计（plan）

## 1. 现状与落点

> 行号为**缺陷定位**（本单一度基于的分支基线 `merge-base 4f71b152`）时的引用，rebase 到
> `dev-zj` 最新 tip（`db9ae0ad`）后基线自身新增了 297 个 commit，行号会漂移；实现落点以
> 第 4 节文件清单为准，不随基线推进逐轮同步行号。

| 位置 | 现状 | 问题 |
|---|---|---|
| `src/domains/runtime/engine/agent.py:744` `_probe_hermes_acp_once` | 每轮 `session/new`，无会话复用、无持久化 | 每轮一条 Hermes 会话（噪声根源） |
| 同上 `:883` | `mkdtemp(prefix="hermes-probe-")`，`finally` 无条件 `rmtree` | 会话 cwd 每轮变化；固定目录改造后必须保留目录 |
| `src/domains/runtime/engine/agent.py:591` | `_PROBE_INTERVAL = 600` | 探针频率高（叠加 server 侧循环约 164 条/天） |
| `src/domains/runtime/routes/runtime.py:1063` | 新鲜窗口 = 2×`RUNTIME_PROBE_INTERVAL`，**硬编码缺省 600** | 若只改 worker 侧缺省，窗口(1200s) 短于间隔(1800s) → #700 healthy 抖动复发 |
| `src/domains/insight/observability/engine_probe.py:31` | 第二个探活驱动，`_PROBE_INTERVAL = 600` | 与 worker 循环共用同一探活实现，同样产生会话/FTS 噪声 |

## 2. 目标形态

### 2.1 探针会话复用（A）

新增模块内私有状态存取（与 `_probe_hermes_acp_once` 同文件，纯函数、无新依赖）：

```
<config_dir>/state/probe-session.json
{ "version": 1,
  "sessions": { "<cli_path>": { "sessionId": "...", "updatedAt": "..." } } }
```

- 路径基址 = `os_adapter.config_dir()`（实例解析入口）：默认目录安装 `~/.grape`
  （root 安装 `/etc/grape`），自定义 `--dir` 安装 `<install>/etc`。状态文件与固定 cwd
  因此按实例分目录——同一 HOME 上的多个 worker 不串用会话、不共用 cwd（避免不同
  `HERMES_HOME` 时「A 的 id 在 B 不存在 → 每轮回落 `session/new`」的静默失效）；
- 状态文件按 **engine/cli 维度**（key = `cli_path`）隔离，多引擎互不串用；
- 读：文件缺失/损坏/键缺失/类型异常一律返回空串（静默降级 = 本轮回落 `session/new`）；
- 写：`<file>.tmp` + `os.replace` 原子替换；目录创建/写入失败只 `log.debug`，不抛（探活不因状态文件故障失败）；
- 首次成功 `session/new` 后立即写回；`session/resume` 失败回落 `session/new` 成功后覆盖写回。

**协议名对齐（重要）**：本仓权威协议对照（`docs/issues/hwcloud-runtime-acp-design.md`
能力矩阵）记录 **hermes 支持 `session/resume`（不带历史回放续接）而*不*支持
`session/load`（带历史回放，仅 hwcloud 有）**，且 hermes 的续接实参为
`{"cwd", "sessionId", "mcpServers": []}`（见 `agents/hermes_acp.py:598`）。因此 Spec 中
「`session/load` 优先」在 hermes 上的等价动作是 `session/resume`——发 `session/load`
只会得到 method-not-found 再回落，白等一个超时预算。实现按 `session/resume` 落地，
命名差异在 PR 与本文档显式登记。

**成功判定**：hermes 对**不存在**的 sessionId **不返回 error**，而是静默新建一个会话并
返回**不含 sessionId** 的结果（`agents/hermes_acp.py:615` 事故注记）。因此
`resume` 必须同时满足「无 error」且「能提取到 sessionId」才算复用成功，否则回落
`session/new`——否则会把陈旧 id 带进 prompt，命中 `session not found` 而误判 refusal。

sessionId 提取对齐 `hermes_acp._extract_session_id`（顶层 `sessionId` /
`_meta.hermes.sessionProvenance.acpSessionId`）。该提取器在本仓已有 3 份
（`hermes_acp` / `hwcloud_acp` / `sandbox/wrappers/acp_wrapper`），层内各持一份是既有
约定；本实现按同口径新增第 4 份并注释指向单源参考，不新增跨层 import 边（避免动 R5 环白名单）。

### 2.2 固定探针工作目录（B）

- `<config_dir>/probe-workspace`，`os.makedirs(exist_ok=True)`（与状态文件同一实例基址，见 2.1）；
- 创建失败（实例配置目录只读/异常）→ 回落 `mkdtemp(prefix="hermes-probe-")`，并在 `finally` 清掉；
- 固定目录**不再** `rmtree`（复用会话的 cwd 必须稳定；误删还会带走进程内并发探针的工作目录）；
- 会话随子进程 terminate 结束，cwd 目录仅做容器，无残留风险。

### 2.3 探针频率（D）

新增叶子模块 `src/domains/runtime/engine/probe_defaults.py`：

```python
DEFAULT_PROBE_INTERVAL_SECONDS = 1800
```

- `agent.py::_PROBE_INTERVAL` 缺省改用它（`RUNTIME_PROBE_INTERVAL` 覆盖语义不变）；
- `routes/runtime.py::_resolve_probe_fresh_window` 缺省间隔改用它 → 缺省窗口 3600s，
  与探测周期同源（否则窗口短于周期，#700 的 re-register 抖动会复发）；
- `insight/observability/engine_probe.py::_PROBE_INTERVAL` 改用它 —— 两个驱动共用同一
  探活实现，频率不同源会互相抵消降噪收益。
- 叶子模块**不 import 任何模块**，避免新增模块级导入边（check-arch R5 环白名单为集合相等口径）。

### 2.4 外部配合约定（C）

写入 `docs/issue-6187/hermes-acp-probe-session-contract.md`：探针会话按
`ephemeral`（不落库）或 `hidden=1`（落库但不在列表/选择器/FTS 出现）二选一；给出
可识别探针会话的三个稳定信号（固定 cwd、`clientInfo.name=grape-probe`、
sessionId 持久化文件）；无法配合时 A+B+D 的降噪边界（会话行 0 新增，
`messages_fts`/`title_generation` 仍有每轮一次 prompt 的增量，属 Hermes 侧未配合部分）。

## 3. 变更清单

| # | 文件 | 变更 |
|---|---|---|
| 1 | `src/domains/runtime/engine/probe_defaults.py` | 新增：探活间隔缺省常量（叶子模块） |
| 2 | `src/domains/runtime/engine/agent.py` | `_PROBE_INTERVAL` 缺省 1800；新增状态读写/固定 cwd（路径基址 = `os_adapter.config_dir()`，实例级）/ sessionId 提取辅助；`_probe_hermes_acp_once` 改 resume 优先 + new 回落 + 固定 cwd；`finally` 只清临时目录 |
| 3 | `src/domains/runtime/routes/runtime.py` | 新鲜窗口缺省间隔改用共享常量（1200 → 3600），注释/告警文案同步 |
| 4 | `src/domains/insight/observability/engine_probe.py` | 循环周期改用共享常量（600 → 1800），注释/日志同步 |
| 5 | `src/domains/runtime/agents/cli_capability_probe.py`、`aishell_acp.py` | 仅注释：TTL 缺省 600s 与探活间隔缺省解耦说明（行为不变） |
| 6 | `tests/runtime/test_issue_6187_probe_session_reuse.py` | 新增：复用成功/失败回落/持久化降级/固定 cwd/间隔缺省 5 组用例 |
| 7 | `tests/runtime/test_issue_700_healthy_oscillation.py` | 缺省窗口断言 1200 → 3600（跟随共享常量） |
| 8 | `docs/issue-6187/{spec,plan,task}.md`、`hermes-acp-probe-session-contract.md` | 规格/方案/任务/接口约定 |

## 4. 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|---|---|---|---|
| 复用动作 | `session/load` / `session/resume` | `session/resume` | hermes 无 `load`（本仓协议矩阵实证）；`resume` 实参与本仓 task 路径一致 |
| 复用成功判据 | 仅「无 error」 / 「无 error 且提取到 id」 | 后者 | hermes 对未知 id 静默新建且不回 id，只判 error 会把陈旧 id 带进 prompt 误判 refusal |
| 持久化位置 | 内存 / 文件 | `<config_dir>/state/probe-session.json` | 跨进程、跨重启保持复用；worker 多次重启不重置；由实例解析入口派生 → 同机多实例互不串用 |
| 状态文件故障 | 抛错 / 静默降级 | 静默降级（`log.debug`） | 探活不得因状态文件不可写而失败；降级 = 每轮 `session/new`（现状语义） |
| 工作目录 | `mkdtemp` / 固定目录 | 固定目录 + 临时目录兜底 | cwd 稳定使 Hermes 可识别探针；只读家目录仍可探活 |
| 频率缺省 | 各文各自硬编码 / 共享叶子常量 | 共享常量 | 窗口=2×周期的约束必须同源，否则 #700 抖动复发 |
| 探针 prompt | 保留 / 复用后跳过 | 保留 | 端到端可用性判定（provider+模型）语义不变，验收要求 ok/fail/refused 不变 |

## 5. 已知边界与运维口径

- **复用会话的上下文随轮次增长**：hermes 的 `session/resume` 会让每轮 prompt 携带该会话
  历史（续聊能力本身的代价）。1800s 间隔下 48 轮/天，长跑数月后每轮 input token 会抬高。
  本单不做自动轮换——Spec 验收口径是「`sessions` 新增 0 / 稳态 1 条」，自动轮换会在轮换
  时刻产生新会话行，属改口径的另一决策面。运维缓解：删除 `<config_dir>/state/probe-session.json`（该实例的）
  即强制下一轮 `session/new`；治本依赖 C 项（ephemeral/hidden）。详见接口约定文档。
- **持久化文件的可见性**：仅存放 sessionId 与时间戳（无凭据、无任务数据），位置在实例
  配置目录（`os_adapter.config_dir()`：默认安装 `~/.grape` / root 安装 `/etc/grape` /
  自定义 `--dir` 安装 `<install>/etc`），不随仓库分发。
- **实例口径**：状态文件与固定 cwd 都按实例分目录（基址 = `config_dir()`），同一 HOME 上
  的多个 worker 各自持有自己的 sessionId 与 cwd——不串用会话，也不会因「A 的 id 在 B 不存在」
  而在 B 上每轮回落 `session/new`（降噪静默失效）。升级后各实例首次探活会多一次
  `session/new`（旧路径下的 id 不迁移），随后恢复稳态。
- **并发**：同一实例内 worker 周期探测与 server 侧 insight 循环可能同时探活，共用固定 cwd（幂等创建）
  与同一状态文件（原子替换）；两边各自 resume 同一会话，Hermes 侧按请求串行处理即可。
