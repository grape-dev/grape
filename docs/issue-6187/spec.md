# Issue #6187 — ACP 探活不再污染 Hermes 会话/FTS/标题（Spec 摘要）

> 权威 Spec 见 Issue #6187 评论 207728891（Issue Agent 发布，评级 ready，目标分支 `dev-zj`）。
> 本文件只记录本次实现落地的规格摘要与代码落点，避免与 Issue 评论双份维护时漂移。

## 缺陷

`src/domains/runtime/engine/agent.py::_probe_hermes_acp_once` 每轮探活都是
`initialize → session/new → session/prompt("hi")`：

1. 每轮 `session/new` 让 Hermes 落一行真实会话（`created_source='acp'`），
   默认间隔 600s（144 轮/天）；server 侧 insight 探活循环（`engine_probe`）与
   worker 侧周期探活（`_worker_probe_loop`）**两个驱动**叠加，实测约 164 条/天；
2. 会话列表/选择器被 `Friendly greeting*` 占满，`messages_fts` 被打扰，
   每轮 prompt 还触发一次 auxiliary `title_generation` LLM 调用；
3. 探针 cwd 用 `mkdtemp(prefix="hermes-probe-")`，会话 cwd 每轮变化（Hermes 侧无法按 cwd 识别探针）。

## 修复（A+B+D，C 为外部接口约定）

| 项 | 优先级 | 落地 |
|---|---|---|
| A 复用固定探针会话 | P0 | 首次 `session/new` 拿到 id 持久化到 `<config_dir>/state/probe-session.json`（实例级）；后续优先 `session/resume` 复用，失败回落 `session/new` 并写回 |
| B 固定探针工作目录 | P1 | `<config_dir>/probe-workspace`（`makedirs(exist_ok=True)`，实例级）替代 `mkdtemp`；不可写时回落临时目录（仍在 `finally` 清理） |
| D 降低探针频率 | P2 | `_PROBE_INTERVAL` 默认 600s → 1800s（`RUNTIME_PROBE_INTERVAL` 覆盖语义不变）；server 侧新鲜窗口与 insight 探活循环共用同一默认值 |
| C Hermes 侧配合约定 | P0 兜底 | 见 `hermes-acp-probe-session-contract.md`：探针会话 ephemeral / hidden；无法配合时 A+B+D 兜底 |

## 验收标准（沿用 Issue）

- 连续 24h Hermes `sessions` 表 `created_source='acp'` 新增 0；或稳态仅 1 条 `hidden=1` 的固定探针会话且不出现在列表/选择器；
- 会话列表不再新增 `Friendly greeting*`；
- `messages_fts` 无新增探针问候语、`title_generation` 不再随探针周期触发 —— **依赖 C 项（Hermes 侧 ephemeral/hidden）才可清零**；本仓单 A+B+D 的验收基线以「`sessions` 新增 0 / 列表无新增」为准，`messages_fts` 与 `title_generation` 仅降到 1 条/30min（见 `hermes-acp-probe-session-contract.md` §4 降级矩阵）；
- `/tmp/hermes-probe-*` 无残留（固定目录后正常路径不再产生临时目录）；
- 探活判定语义不变（ok / fail / refused），`session/resume` 失败必须能回落 `session/new`。

## 范围外

- 修改 Hermes upstream 代码；
- 清理线上历史遗留 `Friendly greeting*` 会话（建议另提运维单）。