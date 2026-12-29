"""派发基线三元一致性解析（Issue #7017）。

派发链路会从三处分别取「交付基线」：场景声明的 work_branch（需求目标交付分支）、
注入到任务的 ``GRAPE_WORK_BRANCH``、以及 Issue/PR 派发快照的 ``target_base_ref``。
三者来自不同配置面，可能互相矛盾（如 main / ldw / dev-zrr）。本模块是**唯一**的
基线解析入口：按显式优先级给出确定性 ``resolved_base_ref`` 与 ``resolved_base_sha``，
并在冲突时携带三角标注；任何未声明或不可解析都必须落到可区分的 reason，
不静默择一、不静默回落仓库默认分支。

优先级（需求目标交付分支 > 场景基线 > target_base_ref > 仓库默认）与 #7005
（场景未声明 work_branch 静默回落）、#6874（target_base_sha 无可解析来源）共用：
``baseline_undeclared`` 标识 #7005 签名，``base_sha_unresolved`` 标识 #6874 签名。
"""
from __future__ import annotations

from src.kernel.sha_snapshot import (
    EMPTY_REPO_FIELD,
    ERROR_EMPTY_REPO,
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
REASON_EMPTY_REPO = "empty_repo"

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
                              sha_error: str = "", empty_repo: bool = False) -> dict:
    """按显式优先级解析派发基线三元并返回确定性结果与冲突标注。

    ``delivery_ref`` 是场景声明的需求目标交付分支，``work_branch`` 是注入到任务的
    ``GRAPE_WORK_BRANCH``，``target_base_ref`` 是 Issue/PR 派发快照的分支名。三者中
    有多个不同非空值即判冲突，结果取优先级最高者并在 ``baseline_values`` 保留原值，
    供审计与下游判断。

    ``resolved_sha`` 为已解析到的目标 base sha；为空时按签名区分：三元全未声明归
    ``baseline_undeclared``（#7005），已有基线但 sha 不可解析归 ``base_sha_unresolved``
    （#6874）。``empty_repo=True`` 表示远端尚无任何引用（#7722）：空仓没有 base sha
    是合法初始态，返回 ``empty_repo`` 状态且不置 unresolved。返回结构可直接并入卡片
    payload / 任务 env。
    """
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

    if empty_repo:
        reason = REASON_EMPTY_REPO
    elif conflict:
        reason = REASON_CONFLICT
    elif not any(candidates):
        reason = REASON_UNDECLARED
    else:
        reason = REASON_ALIGNED

    sha = _clean(resolved_sha)
    if sha:
        error = ""
        unresolved = False
    elif reason == REASON_EMPTY_REPO:
        error = _clean(sha_error) or ERROR_EMPTY_REPO
        unresolved = False
    elif reason == REASON_UNDECLARED:
        error = _clean(sha_error) or ERROR_NO_BASE_SHA
        unresolved = True
    elif reason == REASON_CONFLICT:
        # 冲突优先于 sha 不可解析：三角原值并存已让冲突可判，reason 不得被
        # #6874 签名覆盖，否则下游把「冲突派发」误读为「无 sha」。sha 缺失由
        # ``target_base_sha_unresolved`` 单独表达，二者不互斥。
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
        EMPTY_REPO_FIELD: bool(empty_repo),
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
    """只取解析结果里的冲突标注字段（并可空），便于写入 payload / env 而不误触快照。"""
    resolution = resolution if isinstance(resolution, dict) else {}
    return {key: resolution.get(key) for key in (
        ANNOTATION_REASON_FIELD, ANNOTATION_SOURCE_FIELD,
        ANNOTATION_CONFLICT_FIELD, ANNOTATION_VALUES_FIELD,
        ANNOTATION_PRIORITY_FIELD) if key in resolution}
