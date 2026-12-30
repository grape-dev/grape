# Issue #7932 需求文档：技能物化文件 read_file 读取返回空内容

## 背景

工作区 `.skills/` 下的技能物化文件在磁盘上存在有效内容（如 12298 字节），但运行时
`read_file` 对 `.skills/` 路径返回 `content=""`、`total_lines=0`、`file_size=0`，
Agent 被迫回退 shell 读取。Linux worker（反馈 51433）与 Windows worker（反馈 51450，
UTF-8 + CRLF）均复现。

## 目标

- 技能物化落盘统一剥离 UTF-8 BOM 并保留原始行尾（不改写 CRLF/LF），写入后校验落盘字节数。
- 运行时文件读取通道对工作区 `.skills/` 相对/绝对路径做规范化并放行，返回真实
  `content`、`total_lines`、`file_size`。
- 读取结果为空但磁盘存在内容时，与磁盘 stat 一致性兜底并告警，不静默返回空。

## 验收标准

- [ ] `.skills/` 相对/绝对路径、Windows 分隔符、含 BOM/CRLF 的文件均可正常读取。
- [ ] `file_size` 与磁盘字节数一致，`total_lines` 与正文行数一致。
- [ ] 技能物化产物不含 BOM 且保留原始行尾（CRLF/LF 字节不变），二进制文件字节不变。
- [ ] 读取为空但磁盘非空时触发兜底恢复与告警。
- [ ] 越界路径（`.skills/../...`、工作区外绝对路径）被拒绝。
- [ ] 新增 Linux/Windows 等价路径单测，相关既有测试通过。

## 范围外

- 技能内容改写、技能上传/分发逻辑。
- 历史单 #7874 / #7892 的独立根因改造（仅保持编码口径兼容）。
