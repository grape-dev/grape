"""通用审计内核：只依赖 kernel，不 import 业务域。

SQL 写入/查询/清理在 `src.domains.mgmt.audit`（audit_logs 归 mgmt 域）；
非 mgmt 进程写本地队列文件，mgmt 定时消费入链；链头与 seq 只在 mgmt 分配。
"""
__version__ = "0.2.0"
