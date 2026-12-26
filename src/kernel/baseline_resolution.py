from __future__ import annotations

from src.kernel.sha_snapshot import (
    ERROR_NO_BASE_SHA,
    SNAPSHOT_FIELD,
    SNAPSHOT_REF_FIELD,
    SNAPSHOT_SOURCE_FIELD,
    SOURCE_UNRESOLVED,
)

REASON_ALIGNED = "baseline_aligned"
REASON_CONFLICT = "baseline_conflict"
REASON_UNDECLARED = "baseline_undeclared"
REASON_SHA_UNRESOLVED = "base_sha_unresolved"

SOURCE_DELIVERY = "delivery_target"
SOURCE_SCENE_WORK_BRANCH = "scene_work_branch"
SOURCE_TARGET_BASE_REF = "target_base_ref"
SOURCE_REPO_DEFAULT = "repo_default"
SOURCE_NONE = ""

BASELINE_PRIORITY = "delivery_target>scene_work_branch>target_base_ref>repo_default"

ANNOTATION_REASON_FIELD = "baseline_reason"
ANNOTATION_SOURCE_FIELD = "baseline_source"
ANNOTATION_CONFLICT_FIELD = "baseline_conflict"
ANNOTATION_VALUES_FIELD = "baseline_values"
ANNOTATION_PRIORITY_FIELD = "baseline_priority"


def _clean(value) -> str:
    return str(value or "").strip()


def resolve_dispatch_baseline(*, delivery_ref: str = "", work_branch: str = "",
                              target_base_ref: str = "", repo_default: str = "",
                              resolved_sha: str = "", sha_source: str = "",
                              sha_error: str = "") -> dict:
    delivery = _clean(delivery_ref)
    scene = _clean(work_branch)
    target = _clean(target_base_ref)
    default = _clean(repo_default)

    candidates = (delivery, scene, target)
    distinct = []
    for value in candidates:
        if value and value not in distinct:
            distinct.append(value)
    conflict = len(distinct) > 1

    if delivery:
        resolved_ref, source = delivery, SOURCE_DELIVERY
    elif scene:
        resolved_ref, source = scene, SOURCE_SCENE_WORK_BRANCH
    elif target:
        resolved_ref, source = target, SOURCE_TARGET_BASE_REF
    elif default:
        resolved_ref, source = default, SOURCE_REPO_DEFAULT
    else:
        resolved_ref, source = "", SOURCE_NONE

    if conflict:
        reason = REASON_CONFLICT
    elif not any(candidates):
        reason = REASON_UNDECLARED
    else:
        reason = REASON_ALIGNED

    sha = _clean(resolved_sha)
    if sha:
        error = ""
        unresolved = False
    elif reason == REASON_UNDECLARED:
        error = _clean(sha_error) or ERROR_NO_BASE_SHA
        unresolved = True
    elif reason == REASON_CONFLICT:
        error = _clean(sha_error) or ERROR_NO_BASE_SHA
        unresolved = True
    else:
        reason = REASON_SHA_UNRESOLVED
        error = _clean(sha_error) or ERROR_NO_BASE_SHA
        unresolved = True

    return {
        SNAPSHOT_REF_FIELD: resolved_ref,
        SNAPSHOT_FIELD: sha,
        SNAPSHOT_SOURCE_FIELD: _clean(sha_source) if sha else SOURCE_UNRESOLVED,
        "target_base_sha_unresolved": unresolved,
        "target_base_sha_error": error,
        ANNOTATION_REASON_FIELD: reason,
        ANNOTATION_SOURCE_FIELD: source,
        ANNOTATION_CONFLICT_FIELD: conflict,
        ANNOTATION_VALUES_FIELD: {
            "delivery_ref": delivery,
            "work_branch": scene,
            "target_base_ref": target,
        },
        ANNOTATION_PRIORITY_FIELD: BASELINE_PRIORITY,
    }


def baseline_annotation(resolution: dict) -> dict:
    resolution = resolution if isinstance(resolution, dict) else {}
    return {key: resolution.get(key) for key in (
        ANNOTATION_REASON_FIELD, ANNOTATION_SOURCE_FIELD,
        ANNOTATION_CONFLICT_FIELD, ANNOTATION_VALUES_FIELD,
        ANNOTATION_PRIORITY_FIELD) if key in resolution}
