# Issue #7892 方案设计

## 写入端：物化落盘剥离 BOM

1. `src/domains/runtime/engine/skill_materialize.py`
   - 新增 `strip_utf8_bom_text` 文本入口，去除首部 UTF-8 BOM 字符。
   - `materialize_skill_files_atomic` 写文件前调用该入口。
   - `materialize_skill_zip_atomic` 解压后调用统一的 `normalize_skill_dir_text`
     （`storage/skill_sync.py` 的 `_normalize_skill_dir_bom` 委托同一实现）归一化文本
     文件（按 UTF-8 可解码判定，无扩展名白名单），仅剥离 BOM、保留原始行尾，
     二进制文件不动。
   - `materialize_skill_dir_atomic` 复制后同样归一化，保持三条落盘链路一致。
2. `src/domains/runtime/agents/materializer/skill.py`
   - `_write_entry` 经 `strip_utf8_bom_text` 后再调用 sink `write_file`，覆盖沙箱
     sink 的 SKILL.md、references 与其它文本条目写入。

## 读取端：BOM 归一化兜底

`src/domains/runtime/agents/file_bytes.py` 的 `decode_content` 检测 `EF BB BF`
前缀时使用 `utf-8-sig` 解码并保留 `surrogateescape` 语义，通过
`read_text_exact` 服务于 ACP `fs/read_text_file` 入口；不含 BOM 的文件仍按
`utf-8` 解码，行为不变。

## 测试

新增 `tests/runtime/test_issue_7892_skill_bom.py`：
- `materialize_skill_zip_atomic` 输入带 BOM 的 SKILL.md/references，落盘无 BOM，
  二进制文件字节不变；
- `materialize_skill_files_atomic` 输入带 BOM 内容，落盘无 BOM；
- `SkillMaterializer` 经记录 sink 写入 SKILL.md/references，断言内容无 BOM；
- `file_bytes.read_text_exact` 读取含 BOM 与不含 BOM 文件，首行非空且内容一致。
