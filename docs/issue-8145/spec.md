# Spec: Issue #8145 — 技能物化落盘保持原始行尾

## Objective

技能物化将技能文件写入磁盘时按原始字节与原始行尾落盘，不做 LF 到 CRLF 的换行翻译，使含 LF 行尾的 shell 脚本物化后可被 bash 直接执行。

## Scope

### In Scope

- 本地技能文件物化写路径 `src/domains/runtime/engine/skill_materialize.py::materialize_skill_files_atomic`、`write_skill_fallback`、`_atomic_write_text`：写文件禁用文本模式换行翻译，保持原始行尾。
- 服务端技能打包 `src/domains/runtime/engine/service.py::_pack_skill_dir`：读取技能源文件时禁用换行翻译，保证下发内容与源文件行尾一致。
- 回归测试：LF 脚本物化后字节不变且 bash 可直接执行；CRLF 文本物化后字节不变；打包读取保持原始行尾；新用例接入 Windows 冒烟门禁。

### Out of Scope

- 技能包上传、分发链路的上游处理；已有 CRLF 产物迁移；非技能物化文件写入通道；平台页面与文案。

## Acceptance Criteria

- [ ] 含 LF 行尾的脚本经技能物化落盘后行尾保持 LF（不含 `\r\n`）。
- [ ] 物化后的脚本可直接由 bash 执行，不报语法错误。
- [ ] 物化前后行尾一致（LF 与 CRLF 均按原始字节保留）。
- [ ] 相关测试通过，且新用例在 Windows 门禁中执行。
