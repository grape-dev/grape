# Issue #7643 — 方案设计

## 决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 带 ACL/xattr 目标的写入策略 | 必复制 / 回退就地重写 | 能完整复制则原子替换，不能则就地重写 | 元数据与原子性不能兼得时保留元数据 |
| 属性复制失败 | 忽略 / 报错 / 按 errno 安全回退 | 仅 `EPERM`/`EACCES`/`EOPNOTSUPP`/`ENOTSUP`/`ERANGE` 清理临时文件后就地重写；其余 `OSError` 原样抛出 | 元数据不丢，又不把底层 I/O 失败变成可能半写的就地重写 |
| 无属性常规路径 | 增加额外拷贝 / 保持原路径 | 保持原路径（仅一次 `listxattr` 探测） | 避免常规写入行为与性能回归 |
| POSIX ACL 的承载方式 | 单独 ACL API | 作为 `system.posix_acl_access` 属性随 xattr 复制 | Linux 把 ACL 存在该 xattr 里，与扩展属性同一机制，无额外依赖 |

## 实现

`file_bytes.py`：

- `_copy_xattrs(target, tmp)`：`os.listxattr(target)` 列出目标属性，逐个 `getxattr` → `setxattr`
  到临时文件。`EOPNOTSUPP` / `ENOTSUP` / `ENODATA` 视为「文件系统不携带该属性」直接返回；
  其它错误原样抛出，由调用方处理。平台无 `os.listxattr` 时直接返回（无可复制能力）。
- `_atomic_write_bytes`：`chmod` 恢复权限后调用 `_copy_xattrs`；`OSError` 的 errno 属于属性无法
  落地类（`EPERM`/`EACCES`/`EOPNOTSUPP`/`ENOTSUP`/`ERANGE`）时记 warning（目标路径 + errno）、
  删除临时文件并 `_write_in_place`，保留原 inode；其余 errno 原样抛出，由外层异常路径清理临时文件。
  `chmod` 在属性复制之前：先复制的 ACL mask 会被 chmod 改掉。

## 兼容性

- 无 xattr/ACL 的文件：行为与回执不变，仅多一次 `listxattr` 调用；
- 无 xattr API 的平台（如 Windows）：保持原子替换；
- 不新增依赖（仅标准库 `errno`）。

## 风险

| 风险 | 影响 | 缓解 |
|------|------|------|
| `security.*` / `trusted.*` 属性需特权，复制被拒 | 中 | 捕获后回退就地重写，属性随原 inode 保留 |
| 就地回退失去原子性，崩溃可能留半写 | 低 | 仅在目标带属性且无法复制时回退，语义同既有 `_write_in_place` |
| 临时文件残留 | 低 | 回退与异常路径统一 `os.unlink(tmp)` |

## 测试

`tests/runtime/test_issue_7181_file_byte_semantics.py` 追加：

- `test_write_keeps_the_target_posix_acl`：带命名用户 ACL 的目标经写入后 ACL 字节一致、inode 已替换；
- `test_write_keeps_the_target_extended_attributes`：`user.*` 属性写入后保留；
- `test_rejected_attribute_copy_falls_back_to_in_place`：`setxattr` 被拒时 inode 不变、内容与 ACL 正确；
- `test_attribute_copy_io_failure_propagates_without_touching_target`：`ENOSPC`/`EIO` 时异常上抛、原文件字节与 inode 不变、无临时文件残留；
- `test_plain_file_write_still_replaces_the_inode`：无属性文件仍走原子替换。