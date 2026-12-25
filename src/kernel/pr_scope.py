
import json


def normalize_pr_number(value) -> str:
    text = str(value or "").strip().lstrip("#")
    return text if text.isdigit() and text != "0" else ""


def pr_dir_key(pr_number) -> str:
    _pr = normalize_pr_number(pr_number)
    return f"pr-{_pr}" if _pr else ""


def parse_env_extra(value) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def pr_number_from_env_extra(value) -> str:
    return normalize_pr_number(parse_env_extra(value).get("PR_NUMBER") or "")


def source_branch_from_payload(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    pr_obj = {}
    for key in ("pull_request", "merge_request"):
        cand = payload.get(key)
        if isinstance(cand, dict) and cand:
            pr_obj = cand
            break
    obj = payload.get("object_attributes")
    if not isinstance(obj, dict):
        obj = {}
    head = pr_obj.get("head")
    if not isinstance(head, dict):
        head = {}
    ref = (head.get("ref") or pr_obj.get("source_branch")
           or obj.get("source_branch") or "")
    return str(ref or "").strip()
