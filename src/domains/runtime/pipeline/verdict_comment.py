from __future__ import annotations

VERDICT_PASS = "通过"
VERDICT_FAIL = "不通过"
VERDICT_MERGED = "已合入"

_MARKER_PREFIX = "grape-verdict:"


def _norm_sha(value) -> str:
    return str(value or "").strip()


def verdict_marker(pr_number, reviewed_head, merge_head) -> str:
    return (f"{_MARKER_PREFIX}pr={str(pr_number or '').strip()}:"
            f"reviewed_head={_norm_sha(reviewed_head) or '-'}:"
            f"merge_head={_norm_sha(merge_head) or '-'}")


def build_verdict_body(pr_number, verdict, reviewed_head, merge_head) -> str:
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
    return verdict_marker(pr_number, reviewed_head, merge_head) in str(body or "")


def resolve_merge_heads(payload: dict) -> tuple[str, str]:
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
