# Issue #7883 需求文档

按 Issue 最终 Spec（评论 213245406）实现：修复任务派发技能物化链路对含 `references/` 子目录归档的解包/落盘，失败时输出含 skill_id、版本与缺失文件名的明确原因；降级路径保留可读的技能主文件，并在 `[Skill Materialization Notice]`（FALLBACK.md 与 prompt 通知）中携带 skill_id；补充含子目录归档的物化回归用例。
