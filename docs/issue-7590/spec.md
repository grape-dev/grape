# Spec: Issue #7590 — project info 降级路径 README+tree 兜底填充

## 目标
codegraph 不可用时，project-info 仍产出可用的基础基线，让分析阶段不再因全章节 N/A 被迫逐文件取证。

## 现状
- `src/domains/runtime/project_info/builder.py` 的降级分支仅用 `_degraded_candidates_md` 填 graph 的 arch/modules/key_files，capabilities 三入参硬编码 `N/A`。
- 同分支 `meta.note` 声称来自 README + GitCode API，但代码未读取 README。
- `_CODEGRAPH_UNINDEXED_MARKERS` 未覆盖 “isn't available” / “no .codegraph/ index exists” 等占位文案，索引缺失时 `degraded=false` 却全章节占位。

## In Scope
- 降级分支新增 README 解析（标题 / 技术栈线索 / 目录说明），填充 Tech Stack。
- 复用并补充 GitCode tree/contents（读取 README）填充模块清单与关键目录。
- 统一 `meta.degraded` 口径：章节无实质内容或占位文案即 `degraded=true`。
- `meta.note` 统一中文降级提示：写明来源 + 「建议安装 codegraph 获取完整图谱」。

## Out of Scope
- 不改 codegraph 索引本身的生成/安装逻辑。
- 不处理 #7014/#7425 的其它契约问题。

## 验收标准
- [ ] 无 codegraph 仓库执行 `grape repos project info ...`，Tech Stack/模块清单/关键目录有实质内容
- [ ] `meta.degraded` 与章节填充状态一致（占位场景为 true）
- [ ] `meta.note` 含降级来源说明与安装 codegraph 建议
- [ ] 已有 codegraph 仓库输出不回退、不报错
- [ ] 现有测试通过 + 新增测试覆盖新功能