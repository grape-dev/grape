
import re

UPSTREAM_FAILED_CODE_RE = re.compile(r"failed \((\d{3})\)")
UPSTREAM_HTTP_CODE_RE = re.compile(r"HTTP (\d{3})")


def as_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def upstream_status_code(err_or_data) -> int:
    if isinstance(err_or_data, dict):
        code = as_int(err_or_data.get("status_code"))
        if code:
            return code
        text = str(err_or_data.get("error") or "")
    else:
        text = str(err_or_data or "")
    for pattern in (UPSTREAM_FAILED_CODE_RE, UPSTREAM_HTTP_CODE_RE):
        match = pattern.search(text)
        if match:
            return as_int(match.group(1))
    return 0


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

RESULT_HOST_STATUS = {
    RESULT_NO_ADMIN: "admin_required",
    RESULT_REPO_MOVED: "repo_moved",
    RESULT_REPO_DELETED: "repo_deleted",
    RESULT_CREDENTIAL_REJECTED: "credential_denied",
}

MOVED_MARKERS = ("moved", "renamed", "transferred", "redirect")
DELETED_MARKERS = ("deleted", "removed", "gone", "no longer exists")
CREDENTIAL_MARKERS = ("bad credentials", "token expired", "invalid token",
                      "unauthorized", "credential", "revoked")


def classify_repo_failure(status_code, detail="") -> dict:
    code = as_int(status_code)
    text = str(detail or "").lower()
    result = ""
    if (code in (401, 403) or any(m in text for m in CREDENTIAL_MARKERS)) and (
            code == 401 or any(m in text for m in
                               ("bad credentials", "token expired", "invalid token",
                                "unauthorized", "revoked"))):
        result = RESULT_CREDENTIAL_REJECTED
    if not result and any(m in text for m in MOVED_MARKERS):
        result = RESULT_REPO_MOVED
    if not result and any(m in text for m in DELETED_MARKERS):
        result = RESULT_REPO_DELETED
    if not result and code in (403, 404):
        result = RESULT_NO_ADMIN
    if not result:
        return {}
    return {
        "result": result,
        "message": RESULT_MESSAGES[result],
        "host_status": RESULT_HOST_STATUS[result],
        "upstream_status": code,
    }
