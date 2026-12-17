from src.kernel.config import log

ISSUE_OPENED    = "issue_opened"
ISSUE_UPDATED   = "issue_updated"
ISSUE_CLOSED    = "issue_closed"
ISSUE_REOPENED  = "issue_reopened"
ISSUE_ASSIGNED  = "issue_assigned"
ISSUE_LABELED   = "issue_labeled"
ISSUE_COMMENT   = "issue_comment"

PR_OPENED       = "pull_request_opened"
PR_UPDATED      = "pull_request_updated"
PR_CLOSED       = "pull_request_closed"
PR_MERGED       = "pull_request_merged"
PR_REVIEW       = "pull_request_review"
PR_COMMENT      = "note_hook_pr"

PUSH            = "push"
TAG_CREATED     = "tag_created"
RELEASE_CREATED = "release_created"
SKILL_RESOLVE_FAILED = "skill_resolve_failed"
BUILD_START     = "build_start"
BUILD_FAILURE   = "build_failure"
DEPLOY_START    = "deploy_start"
DEPLOY_FINISH   = "deploy_finish"

ROUTABLE_EVENTS = {
    ISSUE_OPENED, ISSUE_UPDATED, ISSUE_COMMENT, ISSUE_LABELED,
    PR_OPENED, PR_UPDATED, PR_MERGED, PR_COMMENT, PR_REVIEW,
}

SKIP_EVENTS = {
    ISSUE_CLOSED, ISSUE_REOPENED, ISSUE_ASSIGNED,
    PR_CLOSED, PUSH,
}

SIDE_EFFECT_EVENTS = {
    ISSUE_CLOSED,
}

ALL_ISSUE_EVENTS = {
    ISSUE_OPENED, ISSUE_UPDATED, ISSUE_CLOSED, ISSUE_REOPENED,
    ISSUE_ASSIGNED, ISSUE_LABELED, ISSUE_COMMENT,
}

ALL_PR_EVENTS = {
    PR_OPENED, PR_UPDATED, PR_CLOSED, PR_MERGED, PR_REVIEW, PR_COMMENT,
}

# 事件标题的唯一来源：标题缺失时按 event_type 单点映射，避免各调用点各拼一份
# 产生语义漂移（Issue #7048）。键覆盖一个事件从创建到终态可能出现的类型。
EVENT_TYPE_TITLES = {
    ISSUE_OPENED: "Issue 创建",
    ISSUE_UPDATED: "Issue 更新",
    ISSUE_CLOSED: "Issue 关闭",
    ISSUE_REOPENED: "Issue 重新打开",
    ISSUE_ASSIGNED: "Issue 指派",
    ISSUE_LABELED: "Issue 标签变更",
    ISSUE_COMMENT: "Issue 评论",
    PR_OPENED: "PR 创建",
    PR_UPDATED: "PR 更新",
    PR_CLOSED: "PR 关闭",
    PR_MERGED: "PR 合并",
    PR_REVIEW: "PR 评审",
    PR_COMMENT: "PR 评论",
    PUSH: "代码推送",
    TAG_CREATED: "标签创建",
    RELEASE_CREATED: "发布创建",
    BUILD_START: "构建开始",
    BUILD_FAILURE: "构建失败",
    DEPLOY_START: "部署开始",
    DEPLOY_FINISH: "部署完成",
    "a2a_event": "A2A 派发",
    "cross_scene_handoff": "跨流水线交接",
    "runtime_blocked": "运行时阻塞",
    "event_skipped": "事件跳过",
    SKILL_RESOLVE_FAILED: "技能解析失败",
}

# 失败回执文案（pipeline_failure_notify）只属于运行时阻塞类事件；带这两段文字的
# 标题出现在 a2a_event 上即为误用，由事件类型映射纠正（Issue #7048）。
_FAILURE_RECEIPT_MARKERS = ("流水线节点执行失败", "流水线节点失败但存在未消费产出")


def event_type_title(event_type) -> str:
    """event_type → 展示标题的唯一映射；未知类型回退事件类型本身。"""
    et = str(event_type or "").strip()
    return EVENT_TYPE_TITLES.get(et, et)


def resolve_event_title(event_type, title) -> str:
    """读侧标题出口：优先落库标题，缺失或与事件类型语义矛盾时按类型映射。

    矛盾判定只覆盖一条已知误用：a2a_event 携带失败回执文案。其余落库标题原样
    透传，不改写历史事件的人工/上游标题。
    """
    et = str(event_type or "").strip()
    text = str(title or "").strip()
    if text and not (et == "a2a_event"
                     and any(m in text for m in _FAILURE_RECEIPT_MARKERS)):
        return text
    return event_type_title(et)


CHANGES_KEY_MAP = {
    "description": "description",
    "title": "title",
    "assignees": "assignees",
    "labels": "labels",
    "body": "description",
    "assignee": "assignees",
    "label": "labels",
    "assignee_id": "assignees",
    "assignee_ids": "assignees",
}


def normalize_changes(raw_changes: dict) -> dict:
    if not isinstance(raw_changes, dict):
        return {}
    result = {}
    for k, v in raw_changes.items():
        canonical_key = CHANGES_KEY_MAP.get(k, k)
        result[canonical_key] = v
    return result


_PR_CHANGE_OLD_KEYS = ("previous", "old", "from", "before")
_PR_CHANGE_NEW_KEYS = ("current", "new", "to", "after")


def _pr_change_pair(value):
    if not isinstance(value, dict):
        return "", ""
    old = ""
    new = ""
    for k in _PR_CHANGE_OLD_KEYS:
        if k in value:
            old = value.get(k)
            break
    for k in _PR_CHANGE_NEW_KEYS:
        if k in value:
            new = value.get(k)
            break
    return str(old or "").strip(), str(new or "").strip()


def pr_target_branch_changed(payload: dict) -> bool:
    if not isinstance(payload, dict):
        return False
    changes = payload.get("_changes")
    if not isinstance(changes, dict) or "target_branch" not in changes:
        changes = payload.get("changes")
    if not isinstance(changes, dict) or "target_branch" not in changes:
        return False
    old, new = _pr_change_pair(changes.get("target_branch"))
    if not new:
        _obj = payload.get("object_attributes", {}) or {}
        new = str(_obj.get("target_branch", "") or "").strip()
    if old and new:
        return old != new
    return True


def pr_update_triggers_subscription(payload: dict) -> bool:
    if not isinstance(payload, dict):
        return False
    _oa = payload.get("object_attributes", {}) or {}
    if (bool(payload.get("commits"))
            or bool(_oa.get("oldrev"))
            or pr_target_branch_changed(payload)):
        return True
    _before = str(payload.get("before") or "").strip()
    _after = str(payload.get("after") or "").strip()
    return bool(_before and _after and _before != _after)


SKILL_RESOLVE_FAILED = "skill_resolve_failed"



FILE_EVENT_TYPES = {PUSH, PR_MERGED, PR_UPDATED}


FILES_BUCKET_LIMIT = 200


_STATUS_ADDED = {"added", "created", "new", "add", "create", "A"}


_STATUS_MODIFIED = {"modified", "changed", "updated", "edit", "modify", "M", "R", "renamed"}


_STATUS_DELETED = {"removed", "deleted", "delete", "D"}


def _file_path(item) -> str:
    if isinstance(item, str):
        return item
    if not isinstance(item, dict):
        return ""
    return str(item.get("path") or item.get("filename") or item.get("name")
               or item.get("new_path") or "")


def _file_entry(item) -> dict:
    path = _file_path(item)
    if not path:
        return {}
    entry = {"path": path}
    if isinstance(item, dict):
        sha = item.get("sha") or item.get("id") or item.get("blob_id")
        if sha:
            entry["sha"] = sha
    return entry


def _append_unique(bucket: list, entry: dict, seen: set) -> None:
    path = entry.get("path")
    if not path or path in seen:
        return
    seen.add(path)
    bucket.append(entry)


def _collect_from_commit(commit: dict, added, modified, deleted,
                         seen_added, seen_modified, seen_deleted) -> None:
    for key in ("added", "new", "added_files"):
        for item in commit.get(key) or []:
            _append_unique(added, _file_entry(item), seen_added)
    for key in ("modified", "changed", "modified_files"):
        for item in commit.get(key) or []:
            _append_unique(modified, _file_entry(item), seen_modified)
    for key in ("removed", "deleted", "deleted_files"):
        for item in commit.get(key) or []:
            _append_unique(deleted, _file_entry(item), seen_deleted)


def _collect_from_file_item(item: dict, added, modified, deleted,
                            seen_added, seen_modified, seen_deleted) -> None:
    status = str(item.get("status") or item.get("change_type") or "").lower()
    entry = _file_entry(item)
    if not entry:
        return
    old_guess = item.get("old_path") or item.get("previous_filename") or ""
    if old_guess and old_guess != entry.get("path"):
        _append_unique(deleted, {"path": old_guess}, seen_deleted)
        _append_unique(added, entry, seen_added)
        return
    if status in _STATUS_DELETED or item.get("deleted_file") is True:
        _append_unique(deleted, entry, seen_deleted)
    elif status in _STATUS_ADDED or item.get("new_file") is True:
        _append_unique(added, entry, seen_added)
    elif status in _STATUS_MODIFIED or item.get("renamed_file") is True:
        old = item.get("old_path") or item.get("previous_filename") or ""
        if old:
            _append_unique(deleted, {"path": old}, seen_deleted)
            _append_unique(added, entry, seen_added)
        else:
            _append_unique(modified, entry, seen_modified)
    else:
        _append_unique(modified, entry, seen_modified)


def _collect_normalized(source, added, modified, deleted,
                        seen_added, seen_modified, seen_deleted) -> None:
    # 三个桶各用独立 seen：同一路径在 add/modify→delete 的多次 commit 中
    # 必须分别保留，deleted 不得因前序 added/modified 去重被吞掉（Issue #996 AC）。
    for key, bucket, seen in (("added", added, seen_added),
                              ("modified", modified, seen_modified),
                              ("deleted", deleted, seen_deleted)):
        values = source.get(key)
        if isinstance(values, list):
            for item in values:
                _append_unique(bucket, _file_entry(item), seen)


def normalize_files(source, limit: int = FILES_BUCKET_LIMIT) -> dict:
    added: list = []
    modified: list = []
    deleted: list = []
    seen_added: set = set()
    seen_modified: set = set()
    seen_deleted: set = set()
    try:
        if isinstance(source, list):
            for item in source:
                if not isinstance(item, dict):
                    continue
                if any(k in item for k in ("added", "modified", "removed", "deleted")):
                    _collect_from_commit(item, added, modified, deleted,
                                         seen_added, seen_modified, seen_deleted)
                else:
                    _collect_from_file_item(item, added, modified, deleted,
                                            seen_added, seen_modified, seen_deleted)
        elif isinstance(source, dict):
            _collect_normalized(source, added, modified, deleted,
                                seen_added, seen_modified, seen_deleted)
            _collect_normalized(
                {"added": source.get("added_files"),
                 "modified": source.get("changed_files") or source.get("modified_files"),
                 "deleted": source.get("deleted_files")},
                added, modified, deleted,
                seen_added, seen_modified, seen_deleted)
            for item in source.get("commits") or source.get("commits_list") or []:
                if isinstance(item, dict):
                    _collect_from_commit(item, added, modified, deleted,
                                         seen_added, seen_modified, seen_deleted)
            for _obj_key in ("pull_request", "merge_request"):
                _pr_obj = source.get(_obj_key)
                if isinstance(_pr_obj, dict) and isinstance(_pr_obj.get("files"), list):
                    for item in _pr_obj["files"]:
                        if isinstance(item, dict):
                            _collect_from_file_item(item, added, modified, deleted,
                                                    seen_added, seen_modified, seen_deleted)
            files = source.get("files")
            if isinstance(files, dict):
                # 幂等复用已归一化形态 payload.files
                _collect_normalized(files, added, modified, deleted,
                                    seen_added, seen_modified, seen_deleted)
            elif isinstance(files, list):
                for item in files:
                    if isinstance(item, dict):
                        _collect_from_file_item(item, added, modified, deleted,
                                                seen_added, seen_modified, seen_deleted)
                    elif isinstance(item, str):
                        _append_unique(modified, {"path": item}, seen_modified)
            changes = source.get("changes")
            if isinstance(changes, list):
                for item in changes:
                    if isinstance(item, dict):
                        _collect_from_file_item(item, added, modified, deleted,
                                                seen_added, seen_modified, seen_deleted)
            elif isinstance(changes, dict):
                _collect_normalized(
                    {"added": changes.get("added_files") or changes.get("added"),
                     "modified": changes.get("changed_files") or changes.get("modified"),
                     "deleted": changes.get("deleted_files") or changes.get("deleted")},
                    added, modified, deleted,
                    seen_added, seen_modified, seen_deleted)
            oa = source.get("object_attributes")
            if isinstance(oa, dict) and isinstance(oa.get("changes"), list):
                for item in oa["changes"]:
                    if isinstance(item, dict):
                        _collect_from_file_item(item, added, modified, deleted,
                                                seen_added, seen_modified, seen_deleted)
    except Exception as e:
        log.warning(f"normalize_files failed: {e}")

    truncated = len(added) > limit or len(modified) > limit
    return {
        "added": added[:limit],
        "modified": modified[:limit],
        "deleted": deleted,
        "truncated": truncated,
    }


def has_file_changes(files: dict) -> bool:
    if not isinstance(files, dict):
        return False
    return bool(files.get("added") or files.get("modified") or files.get("deleted"))
