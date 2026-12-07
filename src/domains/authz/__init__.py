"""authz 域（第 5 进程）——授权判定与配置。

模型真源：`Desktop/auth/.agent-notes/permission-model-v2.md`
边界：不知道业务路由、不 JOIN 业务表、独立库 grape_auth。
"""

__all__ = ["db", "schema", "routes"]