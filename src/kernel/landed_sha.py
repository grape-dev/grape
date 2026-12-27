from __future__ import annotations

import os

from src.kernel.sha_snapshot import same_commit

MODE_ENV = "GRAPE_MERGE_LANDED_SHA_MODE"
MODE_ALARM = "alarm"
MODE_BLOCK = "block"
_BLOCK_VALUES = ("block", "blocking", "enforce", "strict")

LANDED_SHA_FIELD = "landed_sha"
HEAD_AT_MERGE_FIELD = "head_sha_at_merge"
SOURCE_TIP_FIELD = "source_branch_tip_sha"
RECORDED_HEAD_FIELD = "recorded_head_sha"
HEAD_BRANCH_FIELD = "head_branch"
STATUS_FIELD = "landed_sha_status"
MISMATCH_FIELD = "landed_sha_mismatch"
REASON_FIELD = "landed_sha_reason"
LANDED_TREE_FIELD = "landed_tree_sha"
HEAD_TREE_FIELD = "head_tree_sha"
SOURCE_MISMATCH_FIELD = "source_snapshot_mismatch"
SOURCE_REASON_FIELD = "source_snapshot_reason"

RELATION_HEAD_IN_LANDED = "head_in_landed"
RELATION_LANDED_IN_HEAD = "landed_in_head"
RELATION_DIVERGED = "diverged"

STATUS_MATCHED = "matched"
STATUS_TREE_MATCHED = "tree_matched"
STATUS_MISMATCH = "mismatch"
STATUS_UNKNOWN = "unknown"
STATUS_UNVERIFIED = "unverified"

REASON_HEAD_SNAPSHOT_STALE = "head_snapshot_stale"
REASON_SOURCE_TIP_UNRESOLVED = "source_tip_unresolved"
REASON_LANDED_RESOLVED = "landed_sha_matches_head"
REASON_LANDED_TREE_RESOLVED = "landed_tree_matches_head"
REASON_LANDED_CONTAINS_HEAD = "landed_contains_head"
REASON_LANDED_DIFFERS = "landed_sha_differs_from_head"
REASON_LANDED_UNRESOLVED = "landed_sha_unresolved"
REASON_HEAD_UNRESOLVED = "head_sha_unresolved"
REASON_TREE_UNRESOLVED = "tree_unresolved"


def _clean(value) -> str:
    return str(value or "").strip()


def merge_landed_mode() -> str:
    raw = _clean(os.environ.get(MODE_ENV)).lower()
    return MODE_BLOCK if raw in _BLOCK_VALUES else MODE_ALARM


def evaluate_source_snapshot(recorded_head_sha: str, source_tip_sha: str,
                             head_branch: str = "") -> dict:
    recorded = _clean(recorded_head_sha)
    tip = _clean(source_tip_sha)
    if not tip:
        return {
            "mismatch": False,
            "unknown": True,
            "basis": recorded,
            "reason": REASON_SOURCE_TIP_UNRESOLVED,
            RECORDED_HEAD_FIELD: recorded,
            SOURCE_TIP_FIELD: "",
            HEAD_BRANCH_FIELD: _clean(head_branch),
        }
    mismatch = bool(recorded) and not same_commit(recorded, tip)
    return {
        "mismatch": mismatch,
        "unknown": False,
        "basis": tip,
        "reason": REASON_HEAD_SNAPSHOT_STALE if mismatch else "",
        RECORDED_HEAD_FIELD: recorded,
        SOURCE_TIP_FIELD: tip,
        HEAD_BRANCH_FIELD: _clean(head_branch),
    }


def _landed_skeleton(landed: str, head: str) -> dict:
    return {
        STATUS_FIELD: STATUS_UNKNOWN,
        MISMATCH_FIELD: False,
        REASON_FIELD: "",
        LANDED_SHA_FIELD: landed,
        HEAD_AT_MERGE_FIELD: head,
    }


def _resolve_identity(out: dict, landed: str, head: str) -> bool:
    if not landed:
        out[REASON_FIELD] = REASON_LANDED_UNRESOLVED
        return True
    if not head:
        out[REASON_FIELD] = REASON_HEAD_UNRESOLVED
        return True
    if same_commit(landed, head):
        out[STATUS_FIELD] = STATUS_MATCHED
        out[REASON_FIELD] = REASON_LANDED_RESOLVED
        return True
    return False


def evaluate_landed(landed_sha: str, head_sha: str, landed_tree_sha: str = "",
                    head_tree_sha: str = "", relation: str = "") -> dict:
    landed = _clean(landed_sha)
    head = _clean(head_sha)
    landed_tree = _clean(landed_tree_sha)
    head_tree = _clean(head_tree_sha)
    relation = _clean(relation).lower()
    out = _landed_skeleton(landed, head)
    out[LANDED_TREE_FIELD] = landed_tree
    out[HEAD_TREE_FIELD] = head_tree
    if _resolve_identity(out, landed, head):
        return out
    if relation == RELATION_HEAD_IN_LANDED:
        out[STATUS_FIELD] = STATUS_TREE_MATCHED
        out[REASON_FIELD] = REASON_LANDED_CONTAINS_HEAD
        return out
    if relation == RELATION_LANDED_IN_HEAD:
        out[STATUS_FIELD] = STATUS_MISMATCH
        out[MISMATCH_FIELD] = True
        out[REASON_FIELD] = REASON_LANDED_DIFFERS
        return out
    if landed_tree and head_tree and landed_tree == head_tree:
        out[STATUS_FIELD] = STATUS_TREE_MATCHED
        out[REASON_FIELD] = REASON_LANDED_TREE_RESOLVED
        return out
    out[STATUS_FIELD] = STATUS_UNVERIFIED
    out[REASON_FIELD] = REASON_TREE_UNRESOLVED
    return out


def source_snapshot_fields(evaluation: dict) -> dict:
    ev = evaluation if isinstance(evaluation, dict) else {}
    return {
        RECORDED_HEAD_FIELD: ev.get(RECORDED_HEAD_FIELD, ""),
        SOURCE_TIP_FIELD: ev.get(SOURCE_TIP_FIELD, ""),
        HEAD_BRANCH_FIELD: ev.get(HEAD_BRANCH_FIELD, ""),
        SOURCE_MISMATCH_FIELD: bool(ev.get("mismatch")),
        SOURCE_REASON_FIELD: ev.get("reason", ""),
    }


def _payload_objects(payload: dict) -> "tuple[dict, dict]":
    payload = payload if isinstance(payload, dict) else {}
    pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
    if not isinstance(pr_obj, dict):
        pr_obj = {}
    oa = payload.get("object_attributes")
    if not isinstance(oa, dict):
        oa = {}
    return pr_obj, oa


def _sha_of(raw) -> str:
    if isinstance(raw, dict):
        raw = raw.get("sha") or raw.get("id") or raw.get("commit_id")
    return _clean(raw)


_MERGE_COMMIT_KEYS = ("merge_commit_sha", "merge_commit", "merge_sha", "merged_sha")
_SQUASH_COMMIT_KEYS = ("squash_commit_sha",)


def _payload_head_sha(payload: dict) -> str:
    pr_obj, oa = _payload_objects(payload)
    head = pr_obj.get("head") if isinstance(pr_obj.get("head"), dict) else {}
    last_commit = oa.get("last_commit") if isinstance(oa.get("last_commit"), dict) else {}
    return _clean(head.get("sha") or pr_obj.get("sha")
                  or last_commit.get("id") or last_commit.get("sha")
                  or oa.get("sha") or "")


def _payload_landed_sha(payload: dict) -> str:
    pr_obj, oa = _payload_objects(payload)
    payload = payload if isinstance(payload, dict) else {}
    for source in (oa, pr_obj, payload):
        for key in _MERGE_COMMIT_KEYS + _SQUASH_COMMIT_KEYS:
            sha = _sha_of(source.get(key))
            if sha:
                return sha
    return ""


def _payload_merge_method(payload: dict) -> str:
    pr_obj, oa = _payload_objects(payload)
    payload = payload if isinstance(payload, dict) else {}
    state = pr_obj.get("mergeable_state") if isinstance(pr_obj.get("mergeable_state"), dict) else {}
    switch = state.get("merge_request_switch") if isinstance(state.get("merge_request_switch"), dict) else {}
    return _clean(oa.get("merge_method") or payload.get("merge_method")
                  or pr_obj.get("merge_method") or switch.get("merge_method")).lower()


def event_landed_fields(payload: dict) -> dict:
    payload = payload if isinstance(payload, dict) else {}
    landed = _payload_landed_sha(payload)
    head = _payload_head_sha(payload)
    method = _payload_merge_method(payload)
    out = _landed_skeleton(landed, head)
    if _resolve_identity(out, landed, head):
        return out
    if method in ("ff", "fast_forward", "fast-forward"):
        out[STATUS_FIELD] = STATUS_MISMATCH
        out[MISMATCH_FIELD] = True
        out[REASON_FIELD] = REASON_LANDED_DIFFERS
        return out
    out[STATUS_FIELD] = STATUS_UNVERIFIED
    out[REASON_FIELD] = REASON_TREE_UNRESOLVED
    return out
