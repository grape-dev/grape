# Spec: Issue #3439 — project-info 降级原因显式透出（承接上游 Spec）

> 上游 Spec 见 Issue #3439 评论 202194055（issue agent），本文件为 coding 侧落地规格。

## 目标
project-info 知识基线降级（degraded）时输出可诊断的降级原因（机器可读 code + 人类可读说明），产出文档区分「仓库确实无内容」与「生成失败降级」，下游 Agent 不再被全 N/A 伪基线误导。

## 范围
- `src/domains/runtime/project_info/builder.py`：各失败分支归一化 reason → meta。
- meta / `.metadata.json`：
  - `degraded_reason`：机器可读原因码（Issue #2140 契约，单值枚举，`degraded=false` 为空串）。
  - `degraded_reasons`：`[{code, stage, message}]`，与 `degraded_reason` 同枚举表，补充阶段与人类可读说明。
  - `degraded_reason_text`：人类可读摘要（多条以 `；` 连接）。
  - 保留 `degraded` 布尔与 `note` 兼容。
- 渲染层 `_cap` / `_build_graph_md` / `_build_capabilities_md`：degraded 空节 → 「本节未生成：<原因>」；非降级真空 → 「N/A（无对应内容）」。
- prompt 降级提示消费 `degraded_reason` + `degraded_reason_text`。
- `grape repos project info` meta 原样透传（load_project_info 已整包读 meta，补回归测试证明）。
- runbook 补 degraded 取证路径，由下游 Agent 覆盖。

## 不做
- 不修运行环境 codegraph 二进制安装（平台部署侧）；不重构生成架构、不改 codegraph 算法。

## reason code 枚举
与 Issue #2140 统一：`no_source` / `worktree_prepare_failed` / `codegraph_unavailable` / `analysis_error` / `unknown`。
`branches_analyzed_empty` 仅用于 degraded=false 的部分失败披露（分支列表探测失败、回落 main/master 推断），不进入 `degraded_reason`。
未知 code 由归一化 helper 回落 `unknown` 并保留原始 code 于 message，便于后续扩展取证。

## 验收标准（同上游 Spec 5 条）
1. `meta.degraded=true` 时同时输出机器码 `degraded_reason` 与结构化 `degraded_reasons`（code/stage/message）。
2. 基线可生成仓库各节有实质内容，或明确标注不可生成原因。
3. degraded 文档不再全 N/A 伪装，能区分「真空」与「生成失败」。
4. runbook 补 degraded 取证路径。
5. 测试覆盖各 reason code 与渲染区分，现有测试全绿（含 Issue #2140 契约测试）。