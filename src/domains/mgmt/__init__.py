"""Management domain: auth, user, admin, user-facing routes."""

# Issue #5472：仓库级凭据类型口径的单一事实源（repo_manager / mgmt.public 共用）。
# 定义在域根而非某个实现模块，避免 public 反向 import 私有符号 _REPO_CRED_TYPES_ALL。
REPO_CRED_TYPES_ALL = ("bot", "webhook", "workflows_write")
