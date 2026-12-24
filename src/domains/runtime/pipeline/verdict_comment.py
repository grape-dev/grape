"""PR 合入终裁评论（Issue #6584）。

终裁评论是下游自动收口的取证凭据：正文必须带 ``verdict`` / ``reviewed_head`` /
``merge_head``，且同一 ``PR + head`` 只落一条（幂等键写在正文里的纯文本标记行，
不追加 HTML 注释标记）。

放置于 pipeline 域而非评论网关：合入回执、存量回填都从这里取正文与幂等口径，
避免两处各写一份格式。
"""
from __future__ import annotations

VERDICT_PASS = "通过"
VERDICT_FAIL = "不通过"
VERDICT_MERGED = "已合入"

_MARKER_PREFIX = "grape-verdict:"


def _norm_sha(value) -> str:
    return str(value or "").strip()


def verdict_marker(pr_number, reviewed_head, merge_head) -> str:
    """PR + 被审 head + 合并 head 的幂等标记（纯文本，随正文落上游）。"""
    return (f"{_MARKER_PREFIX}pr={str(pr_number or '').strip()}:"
            f"reviewed_head={_norm_sha(reviewed_head) or '-'}:"
            f"merge_head={_norm_sha(merge_head) or '-'}")


def build_verdict_body(pr_number, verdict, reviewed_head, merge_head) -> str:
    """终裁评论正文：判据字段 + 幂等标记。"""
    reviewed = _norm_sha(reviewed_head) or "-"
    merged = _norm_sha(merge_head) or "-"
    return "\n".join([
        f"[Grape] QA 终裁：{verdict}",
        f"verdict: {verdict}",
        f"reviewed_head: {reviewed}",
        f"merge_head: {merged}",
        verdict_marker(pr_number, reviewed, merged),
    ])


def has_verdict_marker(body, pr_number, reviewed_head, merge_head) -> bool:
    """评论正文是否已包含同一 PR+head 的终裁标记（幂等判据）。"""
    return verdict_marker(pr_number, reviewed_head, merge_head) in str(body or "")


def resolve_merge_heads(payload: dict) -> tuple[str, str]:
    """从 PR/MR 事件 payload 取 ``(reviewed_head, merge_head)``。

    ``reviewed_head`` 是合入前的 head.sha（被审提交），``merge_head`` 是合并后
    产物 sha。合并事件不一定同时给出两者，取不到留空交调用方判定。
    """
    payload = payload if isinstance(payload, dict) else {}
    pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
    pr_obj = pr_obj if isinstance(pr_obj, dict) else {}
    obj = payload.get("object_attributes") or {}
    obj = obj if isinstance(obj, dict) else {}
    head = pr_obj.get("head") or {}
    head = head if isinstance(head, dict) else {}
    last_commit = obj.get("last_commit") or {}
    last_commit = last_commit if isinstance(last_commit, dict) else {}
    reviewed = (head.get("sha") or pr_obj.get("sha")
                or last_commit.get("id") or last_commit.get("sha") or "")
    merge = (obj.get("merge_commit_sha") or pr_obj.get("merge_commit_sha")
             or payload.get("merge_commit_sha") or obj.get("sha") or "")
    return _norm_sha(reviewed), _norm_sha(merge)


def verdict_from_qa(status: str, result_text: str, structured: dict | None = None) -> str:
    """QA 事件终态 → 终裁词。无法判定时按合入事实记 ``已合入``。"""
    try:
        from src.domains.runtime.qa_gate import _qa_verdict_source
        verdict, _ = _qa_verdict_source(status, result_text, structured)
    except Exception:
        verdict = ""
    if verdict == "pass":
        return VERDICT_PASS
    if verdict == "fail":
        return VERDICT_FAIL
    return VERDICT_MERGED