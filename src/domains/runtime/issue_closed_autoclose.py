from __future__ import annotations

import hashlib
import os
import time

from src.kernel.config import log
from src.kernel.issue_ident import native_issue_number

AUTOCLOSE_COMPLETED_REASON = "issue_closed_autoclose"
AUTOCLOSE_SOURCE = "issue_closed"
DISPOSITION_ACTION = "auto_cancel"
CANCELLABLE_ISSUE_STATUSES = ("active", "processing")

_SWITCH_PREFIX = "issue-closed-autoclose:switch"
_HANDLED_PREFIX = "issue-closed-autoclose:handled"

def _meta_get(key: str) -> str:
    try:
        from src.domains.mgmt.public import get_meta_value
        return str(get_meta_value(key) or "").strip()
    except Exception as e:
        log.warning(f"issue-closed-autoclose: get meta failed {key}: {e}")
        return ""


def _meta_set(key: str, value: str) -> None:
    from src.domains.mgmt.public import get_meta_value, set_meta_value
    set_meta_value(key, value)
    if str(get_meta_value(key) or "").strip() != str(value).strip():
        raise RuntimeError(f"issue-closed-autoclose: meta write not persisted ({key})")


def get_repo_switch(repo_key: str):
    from src.domains.runtime import meta_switch
    return meta_switch.get_repo(_SWITCH_PREFIX, repo_key)


def set_repo_switch(repo_key: str, enabled: bool) -> None:
    from src.domains.runtime import meta_switch
    meta_switch.set_repo(_SWITCH_PREFIX, repo_key, enabled)


def get_scene_switch(scene_id: str):
    from src.domains.runtime import meta_switch
    return meta_switch.get_scene(_SWITCH_PREFIX, scene_id)


def set_scene_switch(scene_id: str, enabled: bool) -> None:
    from src.domains.runtime import meta_switch
    meta_switch.set_scene(_SWITCH_PREFIX, scene_id, enabled)


def is_enabled(repo_key: str, scene_id: str = "") -> bool:
    from src.domains.runtime import meta_switch
    return meta_switch.is_enabled(_SWITCH_PREFIX, repo_key, scene_id, default=False)


def event_unique_key(repo_key: str, issue_number, evt=None) -> str:
    payload = (evt or {}).get("payload", {}) or {}
    oa = payload.get("object_attributes", {}) or {}
    marker = (oa.get("updated_at") or oa.get("closed_at") or payload.get("created_at")
              or (evt or {}).get("id") or payload.get("id") or "")
    raw = f"{AUTOCLOSE_SOURCE}|{repo_key}|{native_issue_number(issue_number)}|{marker}"
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()[:32]


def was_handled(repo_key: str, issue_number, event_key: str) -> bool:
    if not event_key:
        return False
    raw = _meta_get(f"{_HANDLED_PREFIX}:{repo_key}:{native_issue_number(issue_number)}")
    return raw == event_key


def mark_handled(repo_key: str, issue_number, event_key: str) -> None:
    if not event_key:
        return
    try:
        _meta_set(f"{_HANDLED_PREFIX}:{repo_key}:{native_issue_number(issue_number)}", event_key)
    except Exception as e:
        log.warning(f"issue-closed-autoclose: mark handled failed "
                    f"{repo_key}/#{issue_number}: {e}")


def _issue_variants(issue_number) -> tuple:
    _num = str(native_issue_number(issue_number) or "").strip()
    if not _num:
        return ()
    return (f"#{_num}", _num)


def has_active_pipeline_nodes(repo_key: str, issue_number) -> bool:
    from src.kernel.task_states import ACTIVE_TASK_STATUSES
    _variants = _issue_variants(issue_number)
    if not _variants:
        return False
    _ph = ",".join("?" for _ in ACTIVE_TASK_STATUSES)
    _ip = ",".join("?" for _ in _variants)
    try:
        from src.kernel.owner_db import db_pair
        db, lock = db_pair("runtime")
        with lock:
            c = db.cursor()
            c.execute(
                f"SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id IN ({_ip}) "
                f"AND status IN ({_ph}) LIMIT 1",
                (repo_key, *_variants, *ACTIVE_TASK_STATUSES))
            return c.fetchone() is not None
    except Exception as e:
        log.warning(f"issue-closed-autoclose: active node query failed "
                    f"{repo_key}/#{issue_number}: {e}")
        return True


def _text_mentions_issue_ref(text, issue_num) -> bool:
    if not text:
        return False
    import re
    return re.search(r"issue-" + re.escape(str(issue_num)) + r"(?!\d)", str(text)) is not None


def _has_local_artifact(repo_key: str, issue_number) -> bool:
    _variants = _issue_variants(issue_number)
    if not _variants:
        return False
    _num = str(native_issue_number(issue_number) or "").strip()
    _ip = ",".join("?" for _ in _variants)
    try:
        from src.kernel.owner_db import db_pair
        db, lock = db_pair("runtime")
        with lock:
            c = db.cursor()
            c.execute(
                f"SELECT 1 FROM events WHERE repo_key=? AND issue_id IN ({_ip}) "
                f"AND (event_type LIKE 'pull_request%' OR event_type='note_hook_pr') LIMIT 1",
                (repo_key, *_variants))
            if c.fetchone() is not None:
                return True
            c.execute(
                "SELECT payload, title FROM events WHERE repo_key=? "
                "AND event_type='push' AND (payload LIKE ? OR title LIKE ?)",
                (repo_key, f"%issue-{_num}%", f"%issue-{_num}%"))
            for payload, title in c.fetchall():
                if (_text_mentions_issue_ref(payload, _num)
                        or _text_mentions_issue_ref(title, _num)):
                    return True
            return False
    except Exception as e:
        log.warning(f"issue-closed-autoclose: local artifact query failed "
                    f"{repo_key}/#{issue_number}: {e}")
        return True


def _branch_matches_issue(ref, issue_num) -> bool:
    _ref = str(ref or "").strip()
    if not _ref:
        return False
    _segment = _ref.rsplit("/", 1)[-1]
    _base = f"issue-{issue_num}"
    return _segment == _base or _segment.startswith(_base + "-")


def _pr_source_branch(pr) -> str:
    if not isinstance(pr, dict):
        return ""
    _head = pr.get("head")
    if isinstance(_head, dict):
        return str(_head.get("ref") or _head.get("label") or "")
    if isinstance(_head, str):
        return _head
    return str(pr.get("source_branch") or "")


def _vcs_branch_or_pr_exists(repo_key: str, issue_number):
    _num = str(native_issue_number(issue_number) or "").strip()
    if not _num:
        return None
    try:
        from src.domains.runtime.issues_center import _pr_vcs_client
        client = _pr_vcs_client(repo_key)
        if client is None:
            return None
        try:
            branches, truncated = client.list_branches(max_pages=5, with_truncation=True)
        except Exception:
            branches, truncated = [], True
        for b in branches or []:
            if isinstance(b, dict) and _branch_matches_issue(b.get("name"), _num):
                return True
        prs = client.list_prs(state="all")
        if isinstance(prs, dict) and prs.get("error"):
            return None
        for pr in prs or []:
            if _branch_matches_issue(_pr_source_branch(pr), _num):
                return True
        if truncated:
            return None
        return False
    except Exception as e:
        log.warning(f"issue-closed-autoclose: vcs artifact probe failed "
                    f"{repo_key}/#{issue_number}: {e}")
        return None


def has_code_artifacts(repo_key: str, issue_number) -> bool:
    if _has_local_artifact(repo_key, issue_number):
        return True
    probe = _vcs_branch_or_pr_exists(repo_key, issue_number)
    if probe is None:
        return True
    return bool(probe)


def _issue_status(repo_key: str, issue_number):
    from src.kernel.owner_db import db_pair
    db, lock = db_pair("runtime")
    _num = native_issue_number(issue_number)
    with lock:
        c = db.cursor()
        c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                  (repo_key, _num))
        row = c.fetchone()
    return (row[0] or "") if row else ""


def check_eligibility(repo_key: str, issue_number):
    _status = _issue_status(repo_key, issue_number)
    if not _status:
        return False, "card_missing"
    if _status not in CANCELLABLE_ISSUE_STATUSES:
        return False, f"status_{_status}"
    if has_active_pipeline_nodes(repo_key, issue_number):
        return False, "active_pipeline_node"
    if has_code_artifacts(repo_key, issue_number):
        return False, "code_artifact"
    return True, "eligible"


def _resolve_scene_id(repo_key: str, issue_number) -> str:
    try:
        from src.api.session_store import get_issue_scene
        scene_id, _uid = get_issue_scene(repo_key, f"#{native_issue_number(issue_number)}")
        return scene_id or ""
    except Exception as e:
        log.warning(f"issue-closed-autoclose: resolve scene failed "
                    f"{repo_key}/#{issue_number}: {e}")
        return ""


def _cancel_card(repo_key: str, issue_number, event_key: str) -> int:
    from src.kernel.owner_db import db_pair
    _num = native_issue_number(issue_number)
    _ph = ",".join("?" for _ in CANCELLABLE_ISSUE_STATUSES)
    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(
            "UPDATE issue SET status='cancelled', completed_reason=?, "
            "completed_at=datetime('now') WHERE repo_key=? AND issue_number=? "
            f"AND status IN ({_ph})",
            (AUTOCLOSE_COMPLETED_REASON, repo_key, _num, *CANCELLABLE_ISSUE_STATUSES))
        affected = c.rowcount or 0
        db.commit()
    if not affected:
        return 0
    try:
        from src.api.terminal_disposition import record_disposition
        record_disposition(repo_key, _num, DISPOSITION_ACTION, {
            "source": AUTOCLOSE_SOURCE,
            "event_key": event_key,
            "triggered_at": int(time.time()),
            "reason": AUTOCLOSE_COMPLETED_REASON,
        })
    except Exception as e:
        log.warning(f"issue-closed-autoclose: record disposition failed "
                    f"{repo_key}/#{_num}: {e}")
    log.info(f"issue-closed-autoclose: {repo_key}/#{_num} cancelled "
             f"(source={AUTOCLOSE_SOURCE}, event_key={event_key}, rows={affected})")
    return affected


def handle_issue_closed_event(repo_key: str, issue_number, evt=None) -> dict:
    _num = native_issue_number(issue_number)
    if not _num:
        return {"enabled": False, "applied": False,
                "skip_existing_close": False, "reason": "invalid_issue"}
    scene_id = _resolve_scene_id(repo_key, _num)
    if not is_enabled(repo_key, scene_id):
        return {"enabled": False, "applied": False,
                "skip_existing_close": False, "reason": "switch_off"}
    event_key = event_unique_key(repo_key, _num, evt)
    if was_handled(repo_key, _num, event_key):
        log.info(f"issue-closed-autoclose: duplicate event short-circuited "
                 f"{repo_key}/#{_num} key={event_key}")
        return {"enabled": True, "applied": False,
                "skip_existing_close": True, "reason": "duplicate"}
    eligible, reason = check_eligibility(repo_key, _num)
    if not eligible:
        log.info(f"issue-closed-autoclose: skip {repo_key}/#{_num} reason={reason}")
        return {"enabled": True, "applied": False,
                "skip_existing_close": False, "reason": reason}
    affected = _cancel_card(repo_key, _num, event_key)
    if affected:
        mark_handled(repo_key, _num, event_key)
        return {"enabled": True, "applied": True,
                "skip_existing_close": True, "reason": "cancelled"}
    return {"enabled": True, "applied": False,
            "skip_existing_close": True, "reason": "no_change"}



DELIVERY_STATUS_DELIVERED = "delivered"
DELIVERY_STATUS_PENDING_LANDING = "pending_landing"
DELIVERY_STATUS_NOT_DELIVERED = "not_delivered"
DELIVERY_STATUS_UNKNOWN = "unknown"

_MERGE_COMMIT_KEYS = ("merge_commit_sha", "merge_commit", "merge_sha", "merged_sha")


def resolve_delivery_baseline_branch(repo_key: str, issue_number,
                                     explicit: str = "", payload=None) -> str:
    baseline = str(explicit or "").strip()
    if not baseline and isinstance(payload, dict):
        for key in ("baseline_branch", "work_branch", "base_branch"):
            baseline = str(payload.get(key) or "").strip()
            if baseline:
                break
    if baseline:
        return baseline
    try:
        from src.api.session_store import get_scene_work_branch
        raw = get_scene_work_branch(repo_key, issue_id=str(issue_number))
        if raw:
            return raw
    except Exception as e:
        log.debug(f"issue-closed-autoclose: resolve baseline branch failed "
                  f"repo={repo_key} issue=#{issue_number}: {e}")
    return str(os.environ.get("GRAPE_WORK_BRANCH") or "").strip()


def _pr_state(pr) -> str:
    if not isinstance(pr, dict):
        return ""
    raw = str(pr.get("state") or "").strip().lower()
    if pr.get("merged") or pr.get("merged_at") or raw in ("merged", "merge"):
        return "merged"
    if raw in ("closed", "close"):
        return "closed"
    if raw in ("open", "opened"):
        return "open"
    return raw


def _pr_merge_commit(pr) -> str:
    if not isinstance(pr, dict):
        return ""
    for key in _MERGE_COMMIT_KEYS:
        raw = pr.get(key)
        if isinstance(raw, dict):
            raw = raw.get("sha") or raw.get("id") or ""
        sha = str(raw or "").strip()
        if sha:
            return sha
    diff_refs = pr.get("diff_refs")
    if isinstance(diff_refs, dict):
        sha = str(diff_refs.get("head_sha") or "").strip()
        if sha:
            return sha
    head = pr.get("head")
    if isinstance(head, dict):
        sha = str(head.get("sha") or "").strip()
        if sha:
            return sha
    return ""


def _pr_title(pr) -> str:
    if not isinstance(pr, dict):
        return ""
    return str(pr.get("title") or pr.get("name") or "")


def _is_merge_commit_ancestor_of_baseline(merge_sha: str, baseline_branch: str,
                                          repo_key: str = "",
                                          repo_dir: str = "") -> bool | None:
    merge_sha = str(merge_sha or "").strip()
    baseline = str(baseline_branch or "").strip()
    if not merge_sha or not baseline:
        return None
    if not repo_dir:
        from src.kernel.repo_key import workspace_repo_dir
        repo_dir = workspace_repo_dir(repo_key)
    if not repo_dir:
        return None
    try:
        from src.domains.runtime.engine.branch_guard import _ancestor_relation
    except Exception as e:
        log.warning(f"issue-closed-autoclose: ancestor helper unavailable: {e}")
        return None
    candidates = [baseline]
    if not baseline.startswith("refs/"):
        candidates.append(f"origin/{baseline}")
        candidates.append(f"refs/remotes/origin/{baseline}")
    for ref in candidates:
        try:
            res = _ancestor_relation(merge_sha, ref, repo_dir,
                                     repo_key=repo_key, target=baseline)
        except Exception as e:
            log.warning(f"issue-closed-autoclose: merge-base check failed "
                        f"{merge_sha[:12]}..{ref}: {e}")
            continue
        if res is True:
            return True
        if res is False and ref == candidates[-1]:
            return False
    return None


def classify_issue_delivery(repo_key: str, issue_number, baseline_branch: str = "",
                            repo_dir: str = "", prs: list | None = None) -> dict:
    _num = str(native_issue_number(issue_number) or "").strip()
    if not _num:
        return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "invalid_issue", "prs": []}
    if not repo_dir:
        from src.kernel.repo_key import workspace_repo_dir
        repo_dir = workspace_repo_dir(repo_key)
    if prs is None:
        try:
            from src.domains.runtime.issues_center import _pr_vcs_client
            client = _pr_vcs_client(repo_key)
        except Exception as e:
            log.warning(f"issue-closed-autoclose: delivery client failed "
                        f"{repo_key}/#{_num}: {e}")
            return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "client_error", "prs": []}
        if client is None:
            return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "no_client", "prs": []}
        try:
            prs = client.list_prs(state="all")
        except Exception as e:
            log.warning(f"issue-closed-autoclose: delivery pr query failed "
                        f"{repo_key}/#{_num}: {e}")
            return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "query_error", "prs": []}
        if isinstance(prs, dict) and prs.get("error"):
            return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "query_error", "prs": []}
    if isinstance(prs, dict) and prs.get("error"):
        return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "query_error", "prs": []}

    matched = []
    for pr in prs or []:
        if not isinstance(pr, dict):
            continue
        if (_branch_matches_issue(_pr_source_branch(pr), _num)
                or _text_mentions_issue_ref(_pr_title(pr), _num)):
            matched.append(pr)
    if not matched:
        return {"status": DELIVERY_STATUS_NOT_DELIVERED, "reason": "no_pr", "prs": []}

    merged = [p for p in matched if _pr_state(p) == "merged"]
    if not merged:
        return {"status": DELIVERY_STATUS_NOT_DELIVERED, "reason": "no_merged_pr",
                "prs": matched}

    landed = False
    pending = False
    unverifiable = False
    for pr in merged:
        anc = _is_merge_commit_ancestor_of_baseline(
            _pr_merge_commit(pr), baseline_branch, repo_key, repo_dir)
        if anc is True:
            landed = True
        elif anc is False:
            pending = True
        else:
            unverifiable = True
    if landed:
        return {"status": DELIVERY_STATUS_DELIVERED, "reason": "merged_in_baseline",
                "prs": merged}
    if pending or unverifiable:
        return {"status": DELIVERY_STATUS_PENDING_LANDING,
                "reason": "merged_not_in_baseline", "prs": merged}
    return {"status": DELIVERY_STATUS_NOT_DELIVERED, "reason": "no_merged_pr",
            "prs": matched}
