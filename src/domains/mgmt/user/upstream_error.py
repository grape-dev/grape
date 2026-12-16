"""上游 VCS 失败 → 状态码 / 四类结果语义（Issue #7037 D4，复审 CS5-11 下沉）。

放在 `mgmt/user` 而不是 `mgmt/routes`：判定实现是业务语义（凭据被拒 / 仓库转移 /
仓库删除 / 需管理员授权），数据层（`user.webhook_alignment`）与 HTTP 层
（`routes._vcs_error_map`、`routes.repos`）都要用它。留在 routes 里会让 user 反向
依赖 HTTP 适配层，一旦 routes 再回引 user 就成包级循环。

`routes._vcs_error_map` 继续 re-export 本模块的名字，既有调用方与用例的 import 路径
不变。
"""

import re

# 上游错误有两种报文形态（Issue #4169 实测）：
# - `repo_manager._req` 侧：``GitCode API GET {url} failed (404): {body}``
# - `VcsApiClient` 错误 dict：``{"error": "HTTP 404", "status_code": 404, ...}``
UPSTREAM_FAILED_CODE_RE = re.compile(r"failed \((\d{3})\)")
UPSTREAM_HTTP_CODE_RE = re.compile(r"HTTP (\d{3})")


def as_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def upstream_status_code(err_or_data) -> int:
    """提取上游 HTTP 状态码；非 HTTP 错误（超时/网络/无码）返回 0。

    状态码字段优先（VcsApiClient 错误 dict 自带 `status_code`），再按
    ``failed (404)``（repos 形态）/ ``HTTP 404``（scenes 形态）双正则兜底。

    Args:
        err_or_data: 上游异常（Exception）或 `VcsApiClient` 错误 dict。
    """
    if isinstance(err_or_data, dict):
        code = as_int(err_or_data.get("status_code"))
        if code:
            return code
        # dict 只用 error 文本兜底：detail 是上游全文，其中数字可能被误判成状态码
        text = str(err_or_data.get("error") or "")
    else:
        text = str(err_or_data or "")
    for pattern in (UPSTREAM_FAILED_CODE_RE, UPSTREAM_HTTP_CODE_RE):
        match = pattern.search(text)
        if match:
            return as_int(match.group(1))
    return 0


# ── 仓库访问失败的四类结果语义 ─────────────────────────────────────────────
# 上游 403/404 在托管链路里有四种真实原因，文案与下一步动作各不相同；前端与日志
# 只读 result 语义值，不再把 ``POST .../hooks failed (404)`` 原文透给用户。
# GitHub 对「无权限访问私有仓」按设计回 404（与「仓库不存在」同形），因此 404 默认
# 归「无 admin」而不是删除——只有报文明确带 deleted/removed 才判删除。
RESULT_NO_ADMIN = "no_admin"
RESULT_REPO_MOVED = "repo_moved"
RESULT_REPO_DELETED = "repo_deleted"
RESULT_CREDENTIAL_REJECTED = "credential_rejected"

RESULT_MESSAGES = {
    RESULT_NO_ADMIN: "平台账号不是该仓库管理员，需用仓库管理员的账号重新托管",
    RESULT_REPO_MOVED: "仓库已转移或改名，请按新地址重新托管",
    RESULT_REPO_DELETED: "仓库已删除，由仓库所有者显式解除托管",
    RESULT_CREDENTIAL_REJECTED: "凭据被上游拒绝（已过期或已撤销），请重新绑定凭据",
}

from src.domains.mgmt.user.host_status import TERMINAL

RESULT_HOST_STATUS = {
    RESULT_NO_ADMIN: "admin_required",
    RESULT_REPO_MOVED: "repo_moved",
    RESULT_REPO_DELETED: "repo_deleted",
    RESULT_CREDENTIAL_REJECTED: "credential_denied",
}
#: 上表的取值必须落在 ``host_status.TERMINAL`` 里（同一份终态词表）。
#: 不变量由 ``tests/mgmt/test_issue_7037_host_status_taxonomy.py`` 断言，不在导入期 assert
#: （``python -O`` 下 assert 会被剥离，等于没有约束，还让 import 有副作用）。

MOVED_MARKERS = ("moved", "renamed", "transferred", "redirect")
DELETED_MARKERS = ("deleted", "removed", "gone", "no longer exists")
CREDENTIAL_MARKERS = ("bad credentials", "token expired", "invalid token",
                      "unauthorized", "credential", "revoked")


def classify_repo_failure(status_code, detail="") -> dict:
    """上游失败 → 四类结果语义（``{result, message, host_status}``），无法归类返回空。"""
    code = as_int(status_code)
    text = str(detail or "").lower()
    result = ""
    if code in (401, 403) or any(m in text for m in CREDENTIAL_MARKERS):
        # 凭据本身被拒优先：重新绑定是唯一修复动作。
        if code == 401 or any(m in text for m in
                              ("bad credentials", "token expired", "invalid token",
                               "unauthorized", "revoked")):
            result = RESULT_CREDENTIAL_REJECTED
    if not result and any(m in text for m in MOVED_MARKERS):
        result = RESULT_REPO_MOVED
    if not result and any(m in text for m in DELETED_MARKERS):
        result = RESULT_REPO_DELETED
    if not result and code in (403, 404):
        # 403 = 明确的权限不足；404 = GitHub 对无权限的伪 404，按无 admin 处理。
        result = RESULT_NO_ADMIN
    if not result:
        return {}
    return {
        "result": result,
        "message": RESULT_MESSAGES[result],
        "host_status": RESULT_HOST_STATUS[result],
        "upstream_status": code,
    }
