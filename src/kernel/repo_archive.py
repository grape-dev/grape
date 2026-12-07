"""仓库归档状态识别（Issue #6045）。

任务运行期间目标仓库可能被属主置为 archived，此时：

- push 返回 ``403`` + ``CH.00905403 ... this project has archived``；
- git-repo API 全量返回 ``404 Project not found``（仓库从可见集合消失）。

旧实现把这两种响应裸透传给下游，Agent/用户只能看到「推送失败」/「404」，
无法区分「仓库状态故障」与「代码交付失败」。本模块提供**纯函数**识别与
结构化错误包络（错误码 ``repo_archived`` + request-id + 恢复指引 + 失败层 +
时间点），供 git 代理 / git-repo 代理 / runtime 失败归因共用，保证三层口径一致。

设计约束（对齐 Issue #6045 Spec）：
- 以失败响应特征判别为主，不做每请求前置探测（正常仓库零额外延迟）；
- 只认显式归档文案（``CH.00905403`` / ``project has archived``）与仓库级
  ``Project not found``，不把资源级 404 误判为归档；
- 不改上游 HTTP 状态码语义（保留 403/404），只在 detail 中补结构化字段。
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

REPO_ARCHIVED = "repo_archived"
REPO_ARCHIVED_ERROR_TYPE = "RepoArchivedError"

# 失败层：写路径与代理层的唯一口径
FAILURE_LAYER_GIT_PROXY = "git_proxy"
FAILURE_LAYER_GIT_REPO_API = "git_repo_api"
FAILURE_LAYER_EXECUTION_WRITE = "execution_write"

# 失败分类：仓库状态故障（Issue #6045 验收项）
FAILURE_CATEGORY_REPO_STATE = "repo_state_fault"

REASON_ARCHIVED = "archived_marker"
REASON_DISABLED = "disabled_marker"
REASON_PROJECT_NOT_FOUND = "project_not_found"

_ARCHIVE_MARKERS = (
    "ch.00905403",
    "project has archived",
    "project is archived",
    "project has been archived",
    "project was archived",
    "repository has been archived",
    "repository is archived",
    "repo has been archived",
    "repo is archived",
    "仓库已归档",
    "仓库被归档",
    "仓库已归档或被删除",
)

_DISABLED_MARKERS = (
    "project has been disabled",
    "project is disabled",
    "repository has been disabled",
    "repository is disabled",
    "仓库已禁用",
    "仓库被禁用",
)

_PROJECT_NOT_FOUND_MARKERS = ("project not found",)

#: request-id 提取：优先响应头，其次响应体/错误文本（GitCode push 文案为
#: ``(request-id HEZ.../Pk.../...)``，token 可含 ``/``）。
#: 要求 key 后紧跟分隔符（``:``/``=``/空白），并以负向环视排除
#: ``request_id_available`` 等派生键，避免结构化 JSON 回读误命中。
_REQ_ID_PATTERNS = (
    # JSON / mapping：``"request_id": "abc"`` / ``request_id: abc``
    re.compile(r'["\']?request[-_ ]?id["\']?\s*[:=]\s*["\']?'
               r'([A-Za-z0-9._/+\-]{6,})', re.I),
    # 日志文本：``(request-id HEZ...)`` / ``requestId abc`` / ``request-id=abc``
    re.compile(r'(?<![A-Za-z0-9_])request[-_ ]?id(?![A-Za-z0-9_])[\s:=]+["\']?'
               r'([A-Za-z0-9._/+\-]{6,})', re.I),
    re.compile(r"x-request-id\s*[:=]\s*[\"']?([A-Za-z0-9._/+\-]{6,})", re.I),
)
_REQ_ID_HEADERS = (
    "x-request-id", "request-id", "x-gitcode-request-id",
    "x-gitlab-request-id", "x-github-request-id",
)


def extract_request_id(text: str = "", headers=None) -> str:
    """从响应头 / 响应体 / 错误文本提取 request-id（无则空串）。"""
    if headers is not None:
        try:
            items = headers.items() if hasattr(headers, "items") else ()
        except Exception:  # noqa: BLE001 - 头对象形态异常不阻断识别
            items = ()
        lowered = {str(k).lower(): str(v or "") for k, v in items}
        for key in _REQ_ID_HEADERS:
            val = lowered.get(key)
            if val:
                return val.strip()
    raw = str(text or "")
    for pattern in _REQ_ID_PATTERNS:
        m = pattern.search(raw)
        if m:
            return m.group(1).strip()
    return ""


def is_archived_marker(text: str = "") -> bool:
    """错误文本是否含显式归档特征（CH.00905403 / project has archived 等）。"""
    low = str(text or "").lower()
    return any(marker in low for marker in _ARCHIVE_MARKERS)


def is_disabled_marker(text: str = "") -> bool:
    """错误文本是否含仓库禁用特征（disabled projects 与 archived 同属仓库状态故障）。"""
    low = str(text or "").lower()
    return any(marker in low for marker in _DISABLED_MARKERS)


def is_project_not_found(text: str = "") -> bool:
    """错误文本是否为仓库级 ``Project not found``（archived 后的常见表现）。"""
    low = str(text or "").lower()
    return any(marker in low for marker in _PROJECT_NOT_FOUND_MARKERS)


def classify(status_code, text: str = "") -> str:
    """返回识别原因：``archived_marker`` / ``project_not_found`` / 空串（非归档）。"""
    if is_archived_marker(text):
        return REASON_ARCHIVED
    if is_disabled_marker(text):
        return REASON_DISABLED
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        code = 0
    if code == 404 and is_project_not_found(text):
        return REASON_PROJECT_NOT_FOUND
    return ""


def is_repo_archived(status_code, text: str = "") -> bool:
    """响应是否命中仓库归档特征（纯判别，供各层统一调用）。"""
    return bool(classify(status_code, text))


def classify_text(text: str = "") -> str:
    """仅按错误文本判别（404 视为仓库级 ``Project not found`` 的常见状态码）。

    供只有文本、没有上游状态码的写路径/失败归因复用，避免在调用侧散落 ``404``
    字面量。
    """
    return classify(404, text)


def recovery_guidance(reason: str = "") -> str:
    """可执行恢复指引（按识别原因分流，避免把「改名/删除」误当归档）。"""
    if reason == REASON_DISABLED:
        return ("目标仓库已被禁用（disabled）：请仓库属主在 GitCode 仓库设置中启用后重试；"
                "request-id 可用于向 GitCode 核对仓库状态。")
    if reason == REASON_PROJECT_NOT_FOUND:
        return ("上游返回 Project not found：请确认仓库是否被归档、改名或删除；"
                "若为归档，请仓库属主在 GitCode 仓库设置中取消归档后重试；"
                "若为改名，请重新绑定实际仓库路径。request-id 可用于向 GitCode 核对。")
    return ("目标仓库已被归档：请仓库属主在 GitCode 仓库设置中取消归档（Unarchive），"
            "恢复后重新派发/重试任务；request-id 可用于向 GitCode 核对归档操作。")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_message(repo: str, reason: str, guidance: str) -> str:
    """按识别原因生成可见文案，避免所有 reason 都被拼成 archived/Project not found。

    文案同时保证可被 ``classify`` 回读：disabled 命中「仓库已禁用」、archived 命中
    「仓库已归档」、project_not_found 保留 ``Project not found``。
    """
    name = repo or "(unknown)"
    if reason == REASON_DISABLED:
        return f"仓库 {name} 当前不可写：仓库已禁用（{reason}）。{guidance}"
    if reason == REASON_PROJECT_NOT_FOUND:
        return f"仓库 {name} 当前不可用：上游返回 Project not found（{reason}）。{guidance}"
    return f"仓库 {name} 当前不可写：仓库已归档（{reason or 'unknown'}）。{guidance}"


def archive_failure_fields(payload: dict | None) -> dict:
    """从结构化错误包络提取失败归因字段（最外层重映射的唯一 helper）。

    ``fail_task`` / ``failure_info`` 多处需要把 ``build_error_payload`` 的字段
    搬进 errors / failure_info，统一走本函数，避免各自重映射导致口径分叉。
    """
    payload = payload or {}
    fields = {
        "error_type": payload.get("error_type") or REPO_ARCHIVED_ERROR_TYPE,
        "error_code": payload.get("error_code") or REPO_ARCHIVED,
        "failure_category": payload.get("failure_category") or FAILURE_CATEGORY_REPO_STATE,
        "repo_state_fault": True,
        "failure_layer": payload.get("failure_layer") or FAILURE_LAYER_EXECUTION_WRITE,
        "request_id": payload.get("request_id") or "",
        "failed_at": payload.get("failed_at") or "",
        "recovery": payload.get("recovery") or "",
        "reason": payload.get("reason") or "",
    }
    if payload.get("repo"):
        fields["repo"] = payload["repo"]
    return fields


def build_error_payload(*, status_code=0, text: str = "", headers=None,
                        repo: str = "", provider: str = "", layer: str = "",
                        message: str = "", reason: str = "",
                        request_id: str = "", failed_at: str = "") -> dict:
    """构造结构化错误包络（保留上游 code，追加 ``repo_archived`` 机器可读字段）。"""
    _reason = reason or classify(status_code, text)
    _rid = request_id or extract_request_id(text, headers)
    guidance = recovery_guidance(_reason)
    try:
        _code = int(status_code)
    except (TypeError, ValueError):
        _code = 0
    payload = {
        "code": _code,
        "error_code": REPO_ARCHIVED,
        "error_type": REPO_ARCHIVED_ERROR_TYPE,
        "reason": _reason,
        "repo_state_fault": True,
        "failure_category": FAILURE_CATEGORY_REPO_STATE,
        "failure_layer": layer or FAILURE_LAYER_GIT_REPO_API,
        "request_id": _rid,
        "failed_at": failed_at or _now_iso(),
        "recovery": guidance,
        "message": message or _default_message(repo, _reason, guidance),
        "request_id_available": bool(_rid),
    }
    if repo:
        payload["repo"] = repo
    if provider:
        payload["provider"] = provider
    return payload
