# Issue #7643 — 任务拆解

1. `src/domains/runtime/agents/file_bytes.py`：`_copy_xattrs` 复制扩展属性与 POSIX ACL，
   原子替换前调用，仅按可归因 errno 回退就地重写，其余异常原样抛出。
2. `tests/runtime/test_issue_7181_file_byte_semantics.py`：ACL 保留、xattr 保留、复制被拒回退、
   ENOSPC/EIO 上抛、无属性文件仍原子替换回归。
3. `docs/issue-7643/`：需求文档、方案设计、任务拆解。