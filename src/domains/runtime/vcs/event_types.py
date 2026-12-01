"""跨平台统一事件类型规范（Canonical Event Types）。

所有 VCS backend 归一化时必须映射到这些类型。
不同平台的 webhook payload 结构不同，但归一化后 event_type 统一。

参见 docs/weekly-02/issue-49-multi-vcs-extension-design.md §3.1
"""
from src.kernel.config import log

# === Issue 事件 ===
ISSUE_OPENED    = "issue_opened"
ISSUE_UPDATED   = "issue_updated"      # 内容更新（title/description 变更）
ISSUE_CLOSED    = "issue_closed"
ISSUE_REOPENED  = "issue_reopened"
ISSUE_ASSIGNED  = "issue_assigned"
ISSUE_LABELED   = "issue_labeled"
ISSUE_COMMENT   = "issue_comment"

# === PR 事件 ===
PR_OPENED       = "pull_request_opened"
PR_UPDATED      = "pull_request_updated"
PR_CLOSED       = "pull_request_closed"
PR_MERGED       = "pull_request_merged"
PR_REVIEW       = "pull_request_review"
PR_COMMENT      = "note_hook_pr"

# === 其他 ===
PUSH            = "push"
TAG_CREATED     = "tag_created"
RELEASE_CREATED = "release_created"
# Issue #657/#1758：派发前技能解析失败（fail-fast 事件类型，weekly-11 引入）
SKILL_RESOLVE_FAILED = "skill_resolve_failed"
BUILD_START     = "build_start"
BUILD_FAILURE   = "build_failure"
DEPLOY_START    = "deploy_start"
DEPLOY_FINISH   = "deploy_finish"

# 所有需要阶段矩阵路由的事件
ROUTABLE_EVENTS = {
    ISSUE_OPENED, ISSUE_UPDATED, ISSUE_COMMENT, ISSUE_LABELED,
    PR_OPENED, PR_UPDATED, PR_MERGED, PR_COMMENT, PR_REVIEW,
}

# 不需要 Agent 处理的事件（直接过滤，不创建 event）
SKIP_EVENTS = {
    ISSUE_CLOSED, ISSUE_REOPENED, ISSUE_ASSIGNED,
    PR_CLOSED, PUSH,
}

# 副作用事件（执行副作用后短路，不进入 Agent）
SIDE_EFFECT_EVENTS = {
    ISSUE_CLOSED,  # → close_issue_tasks
}

# 所有 Issue 事件
ALL_ISSUE_EVENTS = {
    ISSUE_OPENED, ISSUE_UPDATED, ISSUE_CLOSED, ISSUE_REOPENED,
    ISSUE_ASSIGNED, ISSUE_LABELED, ISSUE_COMMENT,
}

# 所有 PR 事件
ALL_PR_EVENTS = {
    PR_OPENED, PR_UPDATED, PR_CLOSED, PR_MERGED, PR_REVIEW, PR_COMMENT,
}

# 统一 changes 键名映射（各平台 → canonical）
CHANGES_KEY_MAP = {
    # GitCode
    "description": "description",
    "title": "title",
    "assignees": "assignees",
    "labels": "labels",
    # GitHub
    "body": "description",
    "assignee": "assignees",
    "label": "labels",
    # GitLab
    "assignee_id": "assignees",
    "assignee_ids": "assignees",
}


def normalize_changes(raw_changes: dict) -> dict:
    """将平台专有 changes 键名统一为 canonical 键名。"""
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
    """提取 changes 条目的 (旧值, 新值)，兼容 previous/current、old/new、from/to。"""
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
    """判断 PR 更新事件是否伴随目标分支变化（Issue #4185）。

    仅当 changes 中确实出现 target_branch 变更条目时判定；兼容
    previous/current、old/new、from/to 前后值形态。字段缺失或前后相等时
    返回 False，保持旧行为（缺失/相等按未变化处理）；字段出现但取不到前后
    值时视为已变更（宁可放行重新匹配，也不静默丢失订阅触发）。
    """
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
    """PR update 是否触发 PR 订阅匹配（Issue #4185 单点判定，四处复用）。

    触发条件：有新 commit（payload.commits 或 object_attributes.oldrev 非空）
    或目标分支变化（pr_target_branch_changed）。两者皆无 → False（跳过）。
    """
    if not isinstance(payload, dict):
        return False
    _oa = payload.get("object_attributes", {}) or {}
    if (bool(payload.get("commits"))
            or bool(_oa.get("oldrev"))
            or pr_target_branch_changed(payload)):
        return True
    # GitHub pull_request 载荷既无 commits 数组也无 object_attributes.oldrev（只有
    # pull_request.commits **计数**）：canonical 出口把 synchronize 归一成 update 后，
    # 上面三条恒假 → 真推新提交也被判「无新提交」而 skip（PR 复审不再触发）。
    # GitHub 在顶层给 before/after 两个 head SHA：synchronize 时两者不同；labeled /
    # edited 等纯元数据动作两者相同 → 仍按「无新提交」过滤。
    _before = str(payload.get("before") or "").strip()
    _after = str(payload.get("after") or "").strip()
    return bool(_before and _after and _before != _after)


SKILL_RESOLVE_FAILED = "skill_resolve_failed"


# === Issue #5204：push 到达时判定是否需要重解析关联 MR 元数据 ===
# 同名 head 分支删除重建 / 首次推送 / force-push 都会让远端 tip 变化，
# 但 provider 的 MR 记录可能冻结在旧 head.sha，需要据此信号触发重解析。
def push_target_branch(payload: dict) -> str:
    """push 事件被推送的分支名（委托 pr_resync，单一口径）。"""
    from src.domains.runtime.vcs.pr_resync import push_branch
    return push_branch(payload)


def push_head_tip(payload: dict) -> str:
    """push 事件的新 tip SHA（委托 pr_resync，单一口径）。"""
    from src.domains.runtime.vcs.pr_resync import push_head_sha
    return push_head_sha(payload)


def push_requires_pr_resync(payload: dict, recorded_head_sha: str) -> bool:
    """push 是否需要对记录 ``recorded_head_sha`` 的关联 MR 重解析。"""
    from src.domains.runtime.vcs.pr_resync import push_requires_pr_resync as _inner
    return _inner(payload, recorded_head_sha)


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
    """文件条目统一为 {"path": str, "sha": optional}。"""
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
        # rename：旧路径进 deleted，新路径进 added，保证删除清单可用于守卫预检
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
    """把各平台 payload / commits / files 归一为 files{added,modified,deleted}。

    支持输入：
    - dict 已含 added/modified/deleted（幂等复用）；
    - webhook payload（含 commits / files / changes）；
    - list（commit 列表或 file 列表）。

    返回 {"added": [{"path",...}], "modified": [...], "deleted": [...],
          "truncated": bool}。deleted 全量保留；仅 added/modified 受 limit 截断。
    """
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
            # 顶层 *files 别名（Issue #996 复审）：deleted_files / changed_files
            # 不依赖 normalize_changes 折叠，normalize_files 直接识别。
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
                # 文件维度键可能位于 changes 内部（不折叠为同一键）
                _collect_normalized(
                    {"added": changes.get("added_files") or changes.get("added"),
                     "modified": changes.get("changed_files") or changes.get("modified"),
                     "deleted": changes.get("deleted_files") or changes.get("deleted")},
                    added, modified, deleted,
                    seen_added, seen_modified, seen_deleted)
            # GitLab MR / GitCode diff：object_attributes.changes（dict 形态）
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
