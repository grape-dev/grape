# Issue #7932 方案设计 — 技能物化编码统一与运行时文件读取

## 落点

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/engine/skill_materialize.py` | 文本归一化（仅剥 BOM、保留原始行尾）、二进制精确写入并回读校验字节数、技能目录文本归一化 |
| `src/domains/runtime/storage/skill_sync.py` | `_normalize_skill_dir_bom` 委托 `skill_materialize.normalize_skill_dir_text`，`_compute_skill_hash` 复用统一文本判定/归一化（仅剥 BOM、保留行尾），远端 hash 幂等 |
| `src/domains/runtime/agents/materializer/skill.py` | 沙箱 sink 写入前按同一规则归一化文本 |
| `src/domains/runtime/agents/workspace_read.py` | 工作区路径规范化与 `.skills/` 根/子路径边界校验、dir_fd 逐级 `O_NOFOLLOW` 打开并 `fstat` 复核、真实字节读取、空结果与磁盘 stat 一致性兜底告警 |
| `src/domains/runtime/agents/acp_client.py` | ACP `fs/read_text_file` 接入工作区读取、支持 `line`/`limit`、响应附带 `_meta` 元数据 |
| `src/domains/runtime/agents/hwcloud_acp.py` / `aishell_acp.py` | 客户端构造传入工作区根 `cwd` |

## 关键取舍

- 写入侧统一入口 `write_skill_text_exact` / `normalize_skill_dir_text`：UTF-8 文本剥 BOM、
  保留原始行尾写盘后回读校验字节数，不一致抛 `SkillWriteMismatch`；按 UTF-8 可解码
  统一判定文本（无扩展名白名单），二进制文件保持原字节。
- 读取侧统一入口 `read_workspace_file`：相对路径按工作区根解析，`.skills/` 引用必须落在
  工作区 `.skills/` 之下且 `.skills` 自身 realpath 仍在工作区根内，越界路径抛 `WorkspacePathError`；
  打开前以工作区根 dir_fd 逐级 `O_DIRECTORY|O_NOFOLLOW` 复核并用 `fstat` 确认常规文件，按 fd 读取；
  `file_size` 取 fd `fstat` 实际字节数，`total_lines` 按实际正文计算；读取为空但 `file_size>0` 时重新读盘恢复并记录告警。
- ACP 响应保留协议字段 `content`，元数据放保留扩展位 `_meta`（`total_lines`/`file_size`）。

## 测试

`tests/runtime/test_issue_7932_skill_read_file.py` 覆盖 files/zip/local 物化归一化与字节
校验、沙箱 sink 归一化、`.skills/` 相对/绝对/Windows 分隔符读取、BOM/CRLF 读取、越界
拒绝、空读恢复告警、ACP fs 读取元数据与分页。
