# Issue #7643 — 原子替换保留目标文件的 POSIX ACL 与扩展属性

## 目标

`fs/write_text_file` 经临时文件原子替换落盘时，保留目标文件已有的 POSIX ACL 与扩展属性；
复制无法完整落地时回退为就地重写，保留原 inode 及其元数据。

## 现状

- 来源：PR #4054 架构守护 Medium F4 与第 8 轮 Optional O9；QA 实测写入前存在的 ACL 条目在写入后消失。
- `file_bytes._atomic_write_bytes` 只把属主与权限位复制到同目录临时文件，`os.replace` 换 inode 后
  新 inode 不携带原文件的 `system.posix_acl_access` 与 `user.*` 等扩展属性。
- 就地重写路径（硬链接、只读目录、chown 被拒）保留原 inode，因此这些属性不丢。

## 期望

- 目标存在扩展属性或 ACL 时，在替换前把它们复制到临时文件；
- 属性无法落地（`EPERM`/`EACCES`/`EOPNOTSUPP`/`ENOTSUP`/`ERANGE`）时清理临时文件并回退就地重写；
  `ENOSPC`/`EIO` 等其它 `OSError` 原样抛出，不转成就地重写，原文件保持完好；
- 无扩展属性与 ACL 的常规文件保持原有原子替换路径与回执。

## 范围

In：

- `src/domains/runtime/agents/file_bytes.py` 元数据复制与安全回退；
- `tests/runtime/test_issue_7181_file_byte_semantics.py` 回归用例。

Out：

- 不改变字节级读写语义、变更分类与回执字段；
- 不改变符号链接解析、硬链接就地重写、属主/权限位恢复；
- 不涉及 `fs/read_text_file` 与其他工具，不新增配置开关。

## 验收

- [x] 已设置 POSIX ACL 的目标文件写入后，ACL 条目完整保留。
- [x] 已设置 `user.*` 扩展属性的目标文件写入后，扩展属性完整保留。
- [x] 属性复制被拒（`EPERM`）时写入成功且回退就地重写，inode 与属性保留。
- [x] 属性复制遇 `ENOSPC`/`EIO` 时异常上抛，不进入就地重写，原文件字节与 inode 不变。
- [x] 无 ACL / 扩展属性的常规文件仍走原子替换，回执不变。
- [x] 无 xattr API 的平台保持现有行为，相关用例按能力跳过。

## 优先级

P1（权限元数据静默丢失；常规 workspace 文本文件通常无 ACL/xattr，不阻塞主流程）。