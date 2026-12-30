# Issue #7883 方案设计

1. `src/domains/runtime/engine/skill_materialize.py`：新增 `format_skill_materialize_failure` 统一输出 `skill=… skill_id=… version=… missing=…` 的结构化失败说明；`materialize_skill_files_atomic`、`materialize_skill_zip_atomic`、`materialize_skill_dir_atomic` 均支持透传 skill_id 并在完整性校验失败时带上版本与缺失文件清单（zip/目录路径按归档实际条目递归解包与校验）；`skill_fallback_notice_text` / `write_skill_fallback` 支持 skill_id、版本与缺失文件字段。
2. `src/domains/runtime/agents/materializer/skill.py`：`_write_skill_files` 在条目写失败时仍最后落盘 `SKILL.md` 主文件；降级通知与 `[Skill Materialization Notice]` 携带 skill_id、版本、缺失文件名；写前完整性失败抛出的 `SkillMaterializeError` 同样带结构化字段。
3. `src/domains/runtime/engine/agent.py` 与 `src/domains/runtime/pipeline/event_pipeline.py`：worker/direct 的降级 Notice 与 `FALLBACK.md` 统一携带 skill_id（direct 附版本）。
4. 回归用例：`tests/runtime/test_issue_7883_skill_materialize_references.py` 覆盖含 `references/temp-dir-snippet.md` 的 zip/files/dir 正常物化、缺条目失败的结构化原因、写失败降级保留 SKILL.md 与 Notice 携带 skill_id；更新 #6989 既有断言以对齐「降级保留可读主文件」新口径。
