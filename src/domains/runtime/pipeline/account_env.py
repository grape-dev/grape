import json

from src.kernel.config import log


def normalize_account(value) -> str:
    acc = str(value or "").strip()
    if not acc:
        return ""
    if "/" in acc or "\\" in acc or any(ch.isspace() for ch in acc):
        return ""
    return acc


def task_creator_account(user_id) -> str:
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        uid = 0
    if not uid:
        return ""
    try:
        # user_accounts 归 mgmt：语句只留 mgmt public 一份（`user_accounts_*` 这个
        # 本地兜底句已下线）。失败保留原 fail-open 口径 —— 派生不出创建者就留空并告警，
        # 不让一次跨域读失败打断 autopilot 任务本身。
        from src.domains.mgmt import public as _mgmt_public_account
        return normalize_account(_mgmt_public_account.user_account_username_by_id_any(uid))
    except Exception as e:
        log.warning(f"ACCOUNT_TASK_CREATOR_LOOKUP_FAILED user_id={uid}: {e}")
        return ""


def owner_account_for_repo(repo_key: str) -> str:
    if not repo_key:
        return ""
    try:
        from src.kernel.repo_key import derive_repo_identity, from_repo_key
        _full, _owner, _name = derive_repo_identity(from_repo_key(repo_key), repo_key)
        return normalize_account(_owner)
    except Exception as e:  # noqa: BLE001 - 兜底派生失败不得打断派发
        log.warning(f"ACCOUNT_OWNER_FALLBACK_LOOKUP_FAILED repo_key={repo_key}: {e}")
        return ""


def log_account_alert(kind: str, level: str = "warning", **fields) -> None:
    getattr(log, level)(kind + " " + json.dumps(fields, ensure_ascii=False))
