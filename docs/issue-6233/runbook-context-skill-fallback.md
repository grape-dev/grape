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

正文点名默认不参与绑定：`GRAPE_A2A_CONTEXT_NAMED_SKILL` 未显式开启时，下一棒技能
一律取场景节点绑定，只有调用方在 payload 里显式传 `skill` / `skill_id` 才会覆盖。
升级后不要按正文点名的技能开工，上面的「执行体兜底动作」只适用于未升级且确实需要
按点名跑的实例；复盘旧行为时临时置 `GRAPE_A2A_CONTEXT_NAMED_SKILL=1` 即可。