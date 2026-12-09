# 过渡期 runbook 兜底指引 — context 指名下游技能

> Issue #6233。平台已支持 A2A context 点名目标技能优先物化/下发；本文件是
> 存量外部 runbook（如 `flywheel-review`）在平台版本尚未全量升级期间的兜底指引。

## 适用条件

当 A2A 交办的 `context` 首句显式指名下游技能（例如「flywheel-gate 接办…」），
但执行体收到的 `.skills` 目录仍只有当前节点绑定技能（如 `flywheel-review`）时，
说明目标运行实例尚未升级到 Issue #6233 修复版本。

## 执行体兜底动作

1. 以 context 显式指名的技能为准，自行到仓内读取该技能 `SKILL.md`
   （`skills/<skill-name>/SKILL.md` 或 `.grape/skills/<skill-name>/SKILL.md`）；
2. 按被点名技能的 runbook 执行，不按节点绑定技能的流程开工；
3. 在任务日志/最终回复注明「本次按 context 指名技能 `<name>` 执行（过渡期兜底）」。

## 平台升级后

`agent_logs` 技能来源行会出现 `source=context_named`，`.skills` 目录与
`a2a_event` / 任务书携带目标 `skill_id`，届时可移除本兜底动作。