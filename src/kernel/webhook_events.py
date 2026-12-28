"""Pure webhook event classification shared by runtime ingress and mgmt authz consumers."""

from __future__ import annotations

MEMBER_EVENT_TOKENS = ("member", "membership", "repository_member", "repo_member")
_REPO_RENAME_ACTION_EVENTS = {"renamed"}


def canon_event_header(event_header: str) -> str:
    text = str(event_header or "").strip().lower()
    if text.endswith(" hook"):
        text = text[:-5].strip()
    return text.replace(" ", "_")


def is_member_event(event_header: str, payload: dict) -> bool:
    if not isinstance(payload, dict):
        return False
    canon = canon_event_header(event_header)
    object_kind = str(payload.get("object_kind") or "").strip().lower()
    return (any(tok in canon for tok in MEMBER_EVENT_TOKENS)
            or object_kind in MEMBER_EVENT_TOKENS)


def is_repo_rename_event(event_header: str, payload: dict) -> bool:
    header = str(event_header or "").strip().lower()
    action = ""
    if isinstance(payload, dict):
        action = str(payload.get("action", "") or payload.get("event", "") or "").strip().lower()
    if ("repo" in header or "project" in header) and "rename" in header:
        return True
    _repo_family = "repo" in header or "project" in header
    if not _repo_family:
        return False
    return action in _REPO_RENAME_ACTION_EVENTS


def parse_repo_rename_payload(payload: dict, provider: str) -> dict:
    repo_obj = payload.get("repository") if isinstance(payload, dict) else None
    if not isinstance(repo_obj, dict):
        return {"status": "repo_renamed_skipped", "message": "missing repository object"}
    new_full = str(repo_obj.get("full_name") or "").strip()
    repo_id = str(repo_obj.get("id") or "").strip()
    if not new_full or "/" not in new_full:
        return {"status": "repo_renamed_skipped", "message": "missing repository.full_name"}

    changes = payload.get("changes") if isinstance(payload.get("changes"), dict) else {}
    change_repo = changes.get("repository") if isinstance(changes.get("repository"), dict) else {}
    old_name = ""
    for key in ("name", "full_name"):
        _val = change_repo.get(key)
        if isinstance(_val, dict):
            old_name = str(_val.get("from") or "").strip()
            if old_name:
                break
    if not old_name:
        return {"status": "repo_renamed_skipped",
                "message": "missing changes.repository.name.from"}
    if "/" in old_name:
        old_full = old_name
    else:
        _owner_change = change_repo.get("owner") if isinstance(change_repo.get("owner"), dict) else {}
        old_owner = str(_owner_change.get("from") or "").strip()
        if not old_owner:
            _owner_obj = repo_obj.get("owner") if isinstance(repo_obj.get("owner"), dict) else {}
            old_owner = str(_owner_obj.get("login") or "").strip()
        if not old_owner:
            return {"status": "repo_renamed_skipped", "message": "missing old owner"}
        old_full = f"{old_owner}/{old_name}"

    prov = str(provider or "").strip().lower()
    return {
        "status": "repo_renamed",
        "provider": prov,
        "repo_id": repo_id,
        "old_full_name": old_full,
        "new_full_name": new_full,
        "old_repo_key": f"{prov}:{old_full}",
        "new_repo_key": f"{prov}:{new_full}",
    }