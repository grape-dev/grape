"""mgmt 域对外 lib（读侧）：允许列表约束的通用单表查询 + 常用封装。

安全约束：
- 只能访问 `_TABLES` 中登记的表与列（不是开放 SQL 入口，避免把任意 SQL 透传给 lib）
- 一律参数化（%s），不接受拼接的 where 片段中的值
- 只返回元组/字典，不返回游标

用途：runtime / insight 进程在 lib 模式下读 mgmt 库（三库三机）。
"""
from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.issue_ident import native_issue_number  # Issue #3055

# Issue #3733：autopilot 任务派发状态口径（常量/原因文案单一事实源，runtime 调度器由此取）
from src.domains.mgmt.autopilot_state import (  # noqa: F401
    AUTOPILOT_EMPTY_INSTRUCTION_REASON,
    AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION,
    AUTOPILOT_STATE_OK,
    dispatch_reason,
    reason_for_state,
)

from typing import Any

from src.kernel import db_registry

# Issue #7037：「写仓 Agent」与「托管凭据是否齐备」的对外契约。runtime 派发前要拦
# 「必然跑一轮再失败」的写仓动作，但它只能经本模块拿判据，不能直连
# ``mgmt.user.repo_credential_guard``（域内部模块）。角色集合留在域内，这里只给判定。

def is_write_repo_agent(agent_name: str) -> bool:
    """该 Agent 是否写仓库（派发前需要托管凭据齐备）。"""
    from src.domains.mgmt.user.repo_credential_guard import (
        WRITE_REPO_AGENTS as _WRITE_REPO_AGENTS,
    )

    return str(agent_name or "") in _WRITE_REPO_AGENTS


def repo_credential_incomplete(repo_key: str) -> dict | None:
    """仓库托管凭据缺项；齐备/未托管返回 None（与域内判据同一实现）。"""
    from src.domains.mgmt.user.repo_credential_guard import (
        repo_credential_incomplete as _impl,
    )

    return _impl(repo_key)


def repo_credential_guard_code() -> str:
    """凭据不完整守卫的错误码（``REPO_CREDENTIAL_INCOMPLETE``）。

    调用方要按错误码分流 409，不能自己写死字符串；单一路径来自域内守卫模块。
    """
    from src.domains.mgmt.user.repo_credential_guard import REPO_CREDENTIAL_INCOMPLETE

    return REPO_CREDENTIAL_INCOMPLETE


def require_repo_credentials_complete(
        repo_key: str, action_label: str = "", user=None,
        allow_incomplete_credentials: bool = False) -> None:
    """写仓动作前置：缺**推送凭据**且未显式豁免时抛 409 REPO_CREDENTIAL_INCOMPLETE。

    判据与动作实际需要对齐：webhook / 验签密钥缺失不拦（那是平台收事件的能力，
    不影响写仓）。detail 里 ``missing_fields`` 是阻断项、``repo_missing_fields`` 是全量缺项。

    豁免走 ``allow_incomplete_credentials``（不是派发门禁的 ``force``）：只有明确的
    人工动作、且调用方身份是平台管理员时才真正放行，并写审计。
    """
    from src.domains.mgmt.user.repo_credential_guard import (
        require_repo_credentials_complete as _impl,
    )

    _impl(repo_key, action_label, user, allow_incomplete_credentials)


@contextmanager
def _mgmt_cursor(write: bool = False):
    """mgmt 域游标；单库/测试下回退到进程主库。"""
    conn = None
    fallback = False
    try:
        conn = db_registry.domain_db("mgmt")
    except Exception:
        conn = None
    if conn is None:
        from src.kernel import session_manager

        conn = session_manager.db
        fallback = True
    c = conn.cursor()
    try:
        yield c
        if write and fallback:
            conn.commit()
    except Exception:
        if write and fallback:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        try:
            c.close()
        except Exception:
            pass

# 表 → 允许读取的列（按需增补；新增列必须先登记）
_TABLES: dict[str, set[str]] = {
    "managed_repos": {
        "repo_key", "repo_owner", "repo_name", "full_name", "webhook_id", "dev_scene",
        "bot_username", "created_at", "is_admin", "gitcode_publish_repo", "deploy_url",
        "host_status", "scene_recommend_config", "org_id", "host_user_id", "webhook_secret",
        "bot_token_status", "host_vcs_username", "host_step", "host_error", "host_updated_at",
        "bot_gitcode_token", "gitcode_webhook_token", "bot_github_token", "github_webhook_token",
        # Issue #3759：仓库级 VCS 存在性熔断台账
        "vcs_status", "vcs_missing_since", "vcs_last_error_code", "vcs_last_error_at",
        "vcs_probe_result", "vcs_probe_at", "vcs_next_probe_at", "vcs_fail_count",
    },
    "organization": {"id", "is_personal", "org_scene_id"},
    "devops_pipeline_scene": {
        "id", "scene_id", "repo_key", "scene_type", "org_id", "is_active",
        "name", "display_name", "nodes_json",
    },
    "grape_t_org_dispatch_aggregate": {"dispatch_id", "terminal_status", "status", "comment_posted"},
    "grape_t_org_dispatch_closure": {
        "dispatch_id", "revision", "terminal_status", "status", "seq",
        "comment_posted", "issue_status", "error", "created_at", "updated_at",
    },
    "grape_t_org_dispatch_comment_outbox": {
        "dispatch_id", "target_id", "kind", "revision", "target_status",
        "org_repo_key", "org_issue_number", "repo_key", "child_issue_number",
        "pr_number", "error", "status", "attempts", "next_at",
        "external_comment_id", "last_error", "created_at", "updated_at",
    },
    "agent_shared_knowledge": {
        "id", "scope", "repo_key", "agent_type", "issue_num", "file_path", "status",
        "source_seq", "created_by", "created_at", "obs_key", "content_hash", "updated_at",
        "source", "archived", "description", "name", "org_id",
    },
    "scene_market": {
        "id", "name", "display_name", "version", "description", "market_description", "icon",
        "category_id", "is_featured", "like_count", "source", "source_user_id",
        "recommended_template", "nodes_json", "onboarding", "tags", "author", "content_hash",
        "obs_icon_key", "is_active", "created_by", "updated_by", "created_at", "updated_at",
        "scope", "repo_key", "preset_custom_fields", "org_id",
    },
    "autopilot_tasks": {
        "id", "name", "repo_key", "scene_id", "description", "cron", "agent_chain",
        "issue_number", "max_retry", "enabled", "last_run_at", "next_run_at", "created_at",
        "updated_at", "created_by", "agent_type", "instruction", "skill_name",
        "engine_runtime_ids", "custom_fields", "work_branch",
        # Issue #3733：不可派发状态三列（状态/原因/时间，库内为跨进程权威）
        "dispatch_state", "dispatch_state_reason", "dispatch_state_at",
    },
    "grape_accounts": {
        "id", "username", "email", "email_source", "password_hash", "nickname",
        "avatar_url", "status", "token_version", "email_verified", "email_is_placeholder",
        "created_by_oauth", "last_active_at", "last_login_at", "created_at", "updated_at",
        "username_lower",
    },
    "unified_user_mapping": {
        "user_id", "gitcode_user", "gitcode_nickname", "feishu_open_id", "feishu_name",
        "github_login", "dingtalk_user_id", "updated_at", "app_id", "gitcode_id",
    },
}


def available() -> bool:
    """本域 lib 是否可用：**必须配置了本域自有 DSN**（`uses_own_dsn`）。

    收紧原因（架构审查 F2）：lib 写原语使用 MySQL 方言（`%s` / `ON DUPLICATE KEY` /
    `NOW()`）。若允许"复用进程库"的路径也返回可用，在 sqlite 后端（单实例/测试拓扑）
    开启 lib 开关会导致绑定参数错误。要求自有 DSN 后，lib 只在三库三机拓扑下生效，
    复用进程库时一律走调用方原有 SQL 兜底。
    """
    from src.kernel import db_registry
    return db_registry.uses_own_dsn("mgmt")


def _check(table: str, columns: list[str]) -> None:
    if table not in _TABLES:
        raise ValueError(f"table '{table}' 未在 mgmt lib 允许列表内")
    unknown = [c for c in columns if c not in _TABLES[table]]
    if unknown:
        raise ValueError(f"column(s) {unknown} 未在 '{table}' 允许列表内")


def fetch_rows(table: str, columns: list[str], where: str = "", params: tuple = (),
               order_by: str = "", limit: int = 0) -> list[tuple]:
    """单表查询：`where` 只放列与占位符（不含值），值走 params。"""
    _check(table, columns)
    sql = f"SELECT {', '.join(columns)} FROM {table}"
    if where:
        sql += f" WHERE {where}"
    if order_by:
        sql += f" ORDER BY {order_by}"
    if limit:
        sql += f" LIMIT {int(limit)}"
    if db_registry.uses_own_dsn("mgmt"):
        with db_registry.cursor("mgmt") as c:
            c.execute(sql, params)
            return [tuple(r) for r in c.fetchall()]
    # 单库/测试拓扑：本域无自有 DSN，lib 连接不可用 → 回退进程主库（G-2）。
    # 主库为 SQLite 时占位符是 `?`；单库 MySQL 仍用 `%s`。
    from src.kernel import session_manager
    from src.kernel.session_manager import _is_mysql_backend

    c = session_manager.db.cursor()
    try:
        c.execute(sql if _is_mysql_backend() else sql.replace("%s", "?"), params)
        return [tuple(r) for r in c.fetchall()]
    finally:
        try:
            c.close()
        except Exception:
            pass


def fetch_one(table: str, columns: list[str], where: str = "", params: tuple = (),
              order_by: str = "") -> tuple | None:
    rows = fetch_rows(table, columns, where, params, order_by, limit=1)
    return rows[0] if rows else None


# ---------- 常用封装（覆盖实际调用点，减少调用方拼接） ----------

def get_repo_field(repo_key: str, field: str) -> Any:
    """取仓库某字段（bot_username / org_id / dev_scene …）；不存在返回 None。"""
    row = fetch_one("managed_repos", [field], "repo_key=%s", (repo_key,))
    return row[0] if row else None


# ---------- 写原语（跨域写；调用方仍需 cross_write.submit 做幂等/补偿） ----------

# 允许外部域（runtime/insight 进程）写入的 managed_repos 列。
# 只登记实际接线用到的列；新增列必须先在此登记再接线（避免 lib 变成任意写入口）。
_REPO_WRITABLE = {"deploy_url", "bot_token_status"}


def set_repo_fields(repo_key: str, fields: dict[str, Any]) -> int:
    """更新 managed_repos 指定列，返回变更行数（幂等：值相同则 0 行）。

    - 只允许 `_REPO_WRITABLE` 内的列，其余列直接 ValueError（不静默忽略）；
    - repo 不存在时返回 0 —— 与调用方原 `UPDATE ... WHERE repo_key=?` 的 rowcount 语义一致。
    """
    unknown = [k for k in fields if k not in _REPO_WRITABLE]
    if unknown:
        raise ValueError(f"column(s) {unknown} not writable through mgmt lib")
    cols = [k for k in fields if k in _REPO_WRITABLE]
    if not cols:
        return 0
    sets = ", ".join(f"{c}=%s" for c in cols)
    with db_registry.cursor("mgmt") as c:
        c.execute(f"UPDATE managed_repos SET {sets} WHERE repo_key=%s",
                  tuple(fields[c] for c in cols) + (repo_key,))
        return int(c.rowcount or 0)


# ---------- Issue #3759：仓库级 VCS 存在性熔断台账 ----------
#
# 「上游 VCS 已不存在」的孤儿仓库卡（如 huaweicloud-mate/repository-requests）
# 没有任何承载事实的字段：每次巡检都逐 issue 打上游、逐条打 404 WARNING，
# 永不收敛。事实源放仓库卡（managed_repos 归 mgmt 域），runtime 进程经本 lib
# 读写；进程内只做短 TTL 缓存，重启不丢、多副本一致。
_VCS_HEALTH_COLUMNS: tuple[str, ...] = (
    "vcs_status",          # ''=未判定 / ok=仓库在上游存在 / vcs_missing=上游已不存在
    "vcs_missing_since",   # 首次判定 vcs_missing 的时间（ISO8601 UTC）
    "vcs_last_error_code", # 最近一次永久失败的上游状态码（'404'/'403'/'401'）
    "vcs_last_error_at",   # 最近一次永久失败时间
    "vcs_probe_result",    # 最近一次仓库级存在性探测结论：exists/missing/unknown
    "vcs_probe_at",        # 最近一次探测时间
    "vcs_next_probe_at",   # 退避后的下一次探测时间（熔断期间不早于此刻放行）
    "vcs_fail_count",      # 连续永久失败计数（决定退避档位）
)
_VCS_HEALTH_INT_COLUMNS = {"vcs_fail_count"}


def get_repo_vcs_health(repo_key: str) -> dict:
    """读取仓库 VCS 存在性台账；无卡/无值返回空 dict（调用方 fail-open）。"""
    row = fetch_one("managed_repos", list(_VCS_HEALTH_COLUMNS), "repo_key=%s", (repo_key,))
    if not row:
        return {}
    return dict(zip(_VCS_HEALTH_COLUMNS, row))


def set_repo_vcs_health(repo_key: str, fields: dict[str, Any]) -> int:
    """更新仓库 VCS 存在性台账，返回变更行数（幂等：同值 0 行）。

    只允许 `_VCS_HEALTH_COLUMNS` 内的列；仓库卡不存在时返回 0（不新建卡）。
    拓扑：本域有自有 DSN（三库）走 lib 连接；单库/测试拓扑回退进程主库
    （与 `fetch_rows` 同款 G-2 口径，否则 sqlite 单实例下熔断状态无处落）。
    """
    unknown = [k for k in fields if k not in _VCS_HEALTH_COLUMNS]
    if unknown:
        raise ValueError(f"column(s) {unknown} not writable through mgmt lib")
    cols = [k for k in fields if k in _VCS_HEALTH_COLUMNS]
    if not cols:
        return 0
    sets = ", ".join(f"{c}=%s" for c in cols)
    sql = f"UPDATE managed_repos SET {sets} WHERE repo_key=%s"
    params = tuple(fields[c] for c in cols) + (repo_key,)
    if db_registry.uses_own_dsn("mgmt"):
        with db_registry.cursor("mgmt") as c:
            c.execute(sql, params)
            return int(c.rowcount or 0)
    from src.kernel import session_manager
    from src.kernel.session_manager import _is_mysql_backend, db_lock

    with db_lock:
        c = session_manager.db.cursor()
        try:
            c.execute(sql if _is_mysql_backend() else sql.replace("%s", "?"), params)
            changed = int(c.rowcount or 0)
            session_manager.db.commit()
            return changed
        finally:
            try:
                c.close()
            except Exception as _e:  # noqa: BLE001
                logging.getLogger(__name__).debug("close cursor failed: %s", _e)


def ensure_repo_row(repo_key: str, repo_owner: str, repo_name: str, full_name: str = "") -> int:
    """幂等补录 managed_repos 最小行（已存在则不动），返回 1=新建 / 0=已存在。"""
    with db_registry.cursor("mgmt") as c:
        c.execute(
            "INSERT IGNORE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (%s, %s, %s, %s)",
            (repo_key, repo_owner, repo_name, full_name or f"{repo_owner}/{repo_name}"))
        return int(c.rowcount or 0)


def get_repo_org_id(repo_key: str) -> Any:
    """仓库所属 org（managed_repos 无 id 列，按 repo_key 唯一键取）。"""
    row = fetch_one("managed_repos", ["org_id"], "repo_key=%s", (repo_key,), "repo_key")
    return row[0] if row else None


def get_org_is_personal(org_id: str) -> bool:
    """组织是否为个人空间（跨域只读口；无记录按 False）。"""
    if not org_id:
        return False
    row = fetch_one("organization", ["is_personal"], "id=%s", (org_id,))
    return bool(row[0]) if row else False


def get_scene_org_metadata(scene_id: str, repo_key: str = "") -> dict[str, str]:
    """场景的组织属性（scene_type/org_id）；仅取启用场景。"""
    where = "scene_id=%s"
    params: list = [scene_id]
    if repo_key:
        where += " AND repo_key=%s"
        params.append(repo_key)
    where += " AND is_active=1"
    row = fetch_one("devops_pipeline_scene", ["scene_type", "org_id"], where, tuple(params))
    return {
        "scene_type": str(row[0] or "") if row else "",
        "org_id": str(row[1] or "") if row else "",
    }


def migrate_org_scene_type() -> None:
    """存量组织场景补写 scene_type='org'（mgmt 域内迁移）。"""
    with _mgmt_cursor(write=True) as c:
        org_scene_ids = [
            r[0] for r in c.execute(
                "SELECT org_scene_id FROM organization "
                "WHERE org_scene_id IS NOT NULL AND org_scene_id<>''").fetchall()
        ]
        legacy = "(scene_type IS NULL OR scene_type='' OR scene_type='standard')"
        prefix = "scene_id LIKE 'custom-org-%'"
        if org_scene_ids:
            marks = ",".join("?" * len(org_scene_ids))
            c.execute(
                f"UPDATE devops_pipeline_scene SET scene_type='org' "
                f"WHERE {legacy} AND ({prefix} OR scene_id IN ({marks}))",
                tuple(org_scene_ids),
            )
        else:
            c.execute(
                f"UPDATE devops_pipeline_scene SET scene_type='org' "
                f"WHERE {legacy} AND {prefix}")


_LEGACY_ORG_SCENE_NODE_IDS = ("org_intake", "org_dispatch", "org_aggregate")
_LEGACY_ORG_SCENE_SKILLS = ("org-intake-cli", "org-dispatch-cli", "org-aggregate-cli")


def _is_legacy_org_scene_nodes(nodes) -> bool:
    """判断节点是否仍是旧的 3 节点组织模板（只升级这一种，不碰自定义场景）。"""
    if not isinstance(nodes, list) or len(nodes) != 3:
        return False
    try:
        return (
            tuple(str(n.get("id") or "") for n in nodes) == _LEGACY_ORG_SCENE_NODE_IDS
            and tuple(str(n.get("skill") or "") for n in nodes) == _LEGACY_ORG_SCENE_SKILLS
        )
    except Exception:
        return False


def migrate_org_scene_vod_node() -> list[dict]:
    """存量组织场景首部补 ``org_vod``（幂等）。

    Issue #2321：4 节点组织模板新增 ``org_vod`` 后，已完成 provisioning 的组织
    不会重跑 ``create_org_scene``。这里只升级仍等于旧 3 节点模板的场景，避免
    覆盖用户自定义节点或 2 节点精简模板（``skip`` 含 org_intake）；旧场景名
    ``组织任务下派 - <org>`` 只在同一守卫命中时改为固定名「组织需求下派」，
    并同步 ``display_name`` / ``description``，避免前端仍显示旧可见名。

    返回每条实际改写记录的摘要（scene_id / repo_key / 旧名→新名 / 节点数），
    供启动迁移写审计；不含节点内容。
    """
    import json as _json  # noqa: PLC0415

    from src.domains.mgmt.pipeline_config import (  # noqa: PLC0415
        ORG_SCENE_DESCRIPTION,
        ORG_SCENE_NODES,
        _get_scene_columns,
        fill_scene_nodes_skill_id,
    )

    cols = _get_scene_columns() or set()
    has_display = "display_name" in cols
    has_desc = "description" in cols
    select_fields = ["id", "scene_id", "repo_key", "name", "nodes_json"]
    if has_display:
        select_fields.append("display_name")
    if has_desc:
        select_fields.append("description")
    pos = {name: i for i, name in enumerate(select_fields)}

    vod_node = dict(ORG_SCENE_NODES[0])
    changes: list[dict] = []
    touched: list[tuple[str, str]] = []
    with _mgmt_cursor(write=True) as c:
        rows = c.execute(
            "SELECT " + ", ".join(select_fields) +
            " FROM devops_pipeline_scene WHERE scene_type='org'").fetchall()
        for row in rows:
            scene_id = row[pos["scene_id"]]
            repo_key = row[pos["repo_key"]]
            name = row[pos["name"]]
            try:
                nodes = _json.loads(row[pos["nodes_json"]] or "[]")
            except Exception:
                continue
            if not isinstance(nodes, list) or not _is_legacy_org_scene_nodes(nodes):
                continue
            old_name = str(name or "")
            old_len = len(nodes)
            nodes = fill_scene_nodes_skill_id(
                [dict(vod_node)] + nodes, repo_key=str(repo_key or ""))
            new_name = ("组织需求下派" if old_name.startswith("组织任务下派")
                        else old_name)
            old_display = (str(row[pos["display_name"]] or "") if has_display
                           else old_name) or old_name
            new_display = ("组织需求下派" if old_display.startswith("组织任务下派")
                           else old_display)
            old_desc = (str(row[pos["description"]] or "") if has_desc else "")
            new_desc = (ORG_SCENE_DESCRIPTION
                        if old_desc in ("", "组织需求接收、任务下派与结果聚合")
                        else old_desc)
            set_parts = ["name=?", "nodes_json=?", "updated_at=datetime('now')"]
            values: list = [new_name, _json.dumps(nodes, ensure_ascii=False)]
            if has_display:
                set_parts.append("display_name=?")
                values.append(new_display)
            if has_desc:
                set_parts.append("description=?")
                values.append(new_desc)
            c.execute(
                "UPDATE devops_pipeline_scene SET " + ", ".join(set_parts) +
                " WHERE id=?", tuple(values + [row[pos["id"]]]),
            )
            changes.append({
                "scene_id": str(scene_id or ""),
                "repo_key": str(repo_key or ""),
                "old_name": old_name,
                "new_name": new_name,
                "old_display_name": old_display,
                "new_display_name": new_display,
                "nodes_before": old_len,
                "nodes_after": len(nodes),
            })
            touched.append((str(scene_id or ""), str(repo_key or "")))
    if touched:
        try:
            from src.domains.mgmt.pipeline_config import invalidate_scene_cache  # noqa: PLC0415
            for scene_id, repo_key in touched:
                invalidate_scene_cache(scene_id, repo_key)
        except Exception:
            pass
    return changes


def normalize_org_scene_node_names() -> int:
    """把存量组织场景节点的中文名归一为 agent tag（vod/issue/coding/qa）。

    只改 ``scene_type='org'`` 的节点 ``name``；节点 id/tag/skill 与其他字段不动，
    避免前端场景卡片/流水线链路继续显示“组织需求分析、组织需求接收…”这类长中文名。
    幂等：已是 tag 的行零写入。返回实际更新的场景数。
    """
    import json as _json  # noqa: PLC0415

    name_by_id = {
        "org_vod": "vod",
        "org_intake": "issue",
        "org_dispatch": "coding",
        "org_aggregate": "qa",
    }
    changed = 0
    with _mgmt_cursor(write=True) as c:
        rows = c.execute(
            "SELECT id, nodes_json FROM devops_pipeline_scene WHERE scene_type='org'"
        ).fetchall()
        for row in rows:
            try:
                nodes = _json.loads(row[1] or "[]")
            except Exception:
                continue
            if not isinstance(nodes, list):
                continue
            touched = False
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                tag = name_by_id.get(str(node.get("id") or ""))
                if tag and str(node.get("name") or "") != tag:
                    node["name"] = tag
                    touched = True
            if not touched:
                continue
            c.execute(
                "UPDATE devops_pipeline_scene SET nodes_json=?, "
                "updated_at=datetime('now') WHERE id=?",
                (_json.dumps(nodes, ensure_ascii=False), row[0]),
            )
            changed += 1
        # 官方 org 模板行（scene_market）同样归一名，否则市场里仍显示旧中文名。
        market_rows = c.execute(
            "SELECT id, nodes_json FROM scene_market "
            "WHERE name='org' AND source='official'"
        ).fetchall()
        for row in market_rows:
            try:
                nodes = _json.loads(row[1] or "[]")
            except Exception:
                continue
            if not isinstance(nodes, list):
                continue
            touched = False
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                tag = name_by_id.get(str(node.get("id") or ""))
                if tag and str(node.get("name") or "") != tag:
                    node["name"] = tag
                    touched = True
            if not touched:
                continue
            c.execute(
                "UPDATE scene_market SET nodes_json=?, updated_at=datetime('now') "
                "WHERE id=?", (_json.dumps(nodes, ensure_ascii=False), row[0]),
            )
            changed += 1
    return changed


def fill_org_scene_template_nodes() -> list[dict]:
    """补齐存量组织场景缺失的标准模板节点（幂等）。

    判定只认 ``scene_type='org'``、恰好少一个标准节点的子集场景（标准模板 4 节点，
    即 3 节点）、且节点 id 全部落在标准集合内、无任何节点用 ``skip`` 声明「有意
    省略」。2 节点精简模板/自定义编排（无论是否写 ``skip``）都不在此处改动。
    插入的节点取 ``ORG_SCENE_NODES`` 对应项并按标准顺序重排。
    返回每条实际改写记录（scene_id / repo_key / 补入的节点 id），供启动迁移审计。
    """
    import json as _json  # noqa: PLC0415

    from src.domains.mgmt.pipeline_config import (  # noqa: PLC0415
        ORG_SCENE_NODES,
        fill_scene_nodes_skill_id,
    )

    canonical = {str(n["id"]): n for n in ORG_SCENE_NODES}
    order = {str(n["id"]): i for i, n in enumerate(ORG_SCENE_NODES)}
    changes: list[dict] = []
    touched: list[tuple[str, str]] = []
    with _mgmt_cursor(write=True) as c:
        rows = c.execute(
            "SELECT id, scene_id, repo_key, nodes_json "
            "FROM devops_pipeline_scene WHERE scene_type='org'"
        ).fetchall()
        for row in rows:
            try:
                nodes = _json.loads(row[3] or "[]")
            except Exception as _e:  # noqa: BLE001 - a broken nodes_json row is left untouched
                log.debug(f"fill_org_scene_template_nodes: skip scene {row[1]!r}: {_e}")
                continue
            if not isinstance(nodes, list) or len(nodes) != len(canonical) - 1:
                continue
            ids = [str(n.get("id") or "") for n in nodes if isinstance(n, dict)]
            if len(ids) != len(nodes) or set(ids) - set(canonical) or len(set(ids)) != len(ids):
                continue
            if any(n.get("skip") for n in nodes if isinstance(n, dict)):
                continue
            missing = [nid for nid in canonical if nid not in ids]
            if not missing:
                continue
            by_id = {str(n.get("id")): dict(n) for n in nodes if isinstance(n, dict)}
            for nid in missing:
                by_id[nid] = dict(canonical[nid])
            merged = fill_scene_nodes_skill_id(
                [by_id[nid] for nid in sorted(by_id, key=lambda x: order[x])],
                repo_key=str(row[2] or ""))
            c.execute(
                "UPDATE devops_pipeline_scene SET nodes_json=?, "
                "updated_at=datetime('now') WHERE id=?",
                (_json.dumps(merged, ensure_ascii=False), row[0]),
            )
            changes.append({"scene_id": str(row[1] or ""),
                            "repo_key": str(row[2] or ""),
                            "added": missing})
            touched.append((str(row[1] or ""), str(row[2] or "")))
    if touched:
        try:
            from src.domains.mgmt.pipeline_config import invalidate_scene_cache  # noqa: PLC0415
            for scene_id, repo_key in touched:
                invalidate_scene_cache(scene_id, repo_key)
        except Exception as _e:  # noqa: BLE001 - cache invalidation failure must not mask the migration result
            log.debug(f"fill_org_scene_template_nodes: cache invalidation failed: {_e}")
    return changes


def refresh_official_org_scene_template(pipelines_path: str) -> int:
    """刷新 ``scene_market`` 中的官方组织模板行（幂等，注册式迁移专用）。

    Issue #2321：原 ``seed_official_scene_market`` 只在老轨首跑执行，存量库不会
    再调用，导致 ``name='org'`` 的行永久停在旧 3 节点模板。此函数由注册式迁移
    调用；不存在该行时补插，存在时仅在内容变化时更新。
    """
    import json as _json  # noqa: PLC0415
    import os as _os  # noqa: PLC0415

    if not _os.path.exists(pipelines_path):
        return 0
    with open(pipelines_path, "r", encoding="utf-8") as fh:
        data = _json.load(fh)
    scene = (data.get("scenes") or {}).get("org") or {}
    if not scene:
        return 0
    nodes = _json.dumps(scene.get("nodes", []), ensure_ascii=False)
    display = scene.get("name", "org")
    desc = scene.get("description", "")
    onb = scene.get("onboarding", "repo-onboarding")
    with _mgmt_cursor(write=True) as c:
        row = c.execute(
            "SELECT id, display_name, description, nodes_json, onboarding, scope "
            "FROM scene_market WHERE name='org' AND source='official' "
            "AND COALESCE(repo_key,'')='' AND COALESCE(source_user_id,'0')='0' "
            "ORDER BY CASE WHEN scope='org' THEN 0 ELSE 1 END, id LIMIT 1"
        ).fetchone()
        if row:
            cur = (str(row[1] or ""), str(row[2] or ""), str(row[3] or ""),
                   str(row[4] or ""), str(row[5] or ""))
            if cur == (display, desc, nodes, onb, "org"):
                return 0
            c.execute(
                "UPDATE scene_market SET scope='org', display_name=?, description=?, "
                "nodes_json=?, onboarding=?, updated_at=datetime('now') WHERE id=?",
                (display, desc, nodes, onb, row[0]),
            )
            return 1
        c.execute(
            "INSERT OR IGNORE INTO scene_market "
            "(name, display_name, version, description, market_description, "
            "category_id, is_featured, like_count, source, source_user_id, "
            "recommended_template, nodes_json, onboarding, is_active, scope) "
            "VALUES ('org', ?, '1.0.0', '', ?, 1, 0, 0, 'official', 0, '', ?, ?, 1, 'org')",
            (display, display, nodes, onb),
        )
        return 1


def seed_official_scene_market(pipelines_path: str) -> int:
    """从 configs/pipelines.json 增量种入官方场景模板（mgmt 域内）。"""
    import json as _json
    import os as _os

    if not _os.path.exists(pipelines_path):
        return 0
    with open(pipelines_path, "r", encoding="utf-8") as fh:
        data = _json.load(fh)
    imported = 0
    with _mgmt_cursor(write=True) as c:
        for sid, scene in (data.get("scenes") or {}).items():
            nodes = _json.dumps(scene.get("nodes", []), ensure_ascii=False)
            scope = "org" if sid == "org" else "official"
            if sid == "org":
                c.execute(
                    "UPDATE scene_market SET scope='org', display_name=?, "
                    "description=?, nodes_json=?, onboarding=?, updated_at=datetime('now') "
                    "WHERE name=? AND source='official' AND scope='official'",
                    (scene.get("name", sid), scene.get("description", ""), nodes,
                     scene.get("onboarding", "repo-onboarding"), sid),
                )
            c.execute(
                "INSERT OR IGNORE INTO scene_market "
                "(name, display_name, version, description, market_description, "
                "category_id, is_featured, like_count, source, source_user_id, "
                "recommended_template, nodes_json, onboarding, is_active, scope) "
                "VALUES (?,?, '1.0.0', '', ?, 1, 0, 0, 'official', 0, '', ?, ?, 1, ?)",
                (sid, scene.get("name", sid), scene.get("name", sid), nodes,
                 scene.get("onboarding", "repo-onboarding"), scope),
            )
            if int(getattr(c, "rowcount", 0) or 0) > 0:
                imported += 1
    return imported


def repo_pr_url(repo_key: str, pr_number) -> str:
    """平台卡驱动的 PR/MR 浏览器地址（runtime 收口评论跨域只读口）。"""
    from src.domains.mgmt.repo_web_urls import pr_url as _impl

    return _impl(repo_key, pr_number)


def repo_url(repo_key: str) -> str:
    """平台卡驱动的仓库根浏览器地址（跨域只读口）。"""
    from src.domains.mgmt.repo_web_urls import repo_url as _impl

    return _impl(repo_key)


def repo_issue_url(repo_key: str, issue_number) -> str:
    """平台卡驱动的 Issue 浏览器地址（runtime 收口评论跨域只读口）。"""
    from src.domains.mgmt.repo_web_urls import issue_url as _impl

    return _impl(repo_key, issue_number)


# Single-source component sets for official-feedback routing (Issue #7025).
# Both feedback_routes_to_official() and feedback_pending_rows SQL derive from
# these constants; adding a new official scope/kind only requires changing here.
_OFFICIAL_FEEDBACK_SCOPES = ("official",)
_OFFICIAL_FEEDBACK_KINDS = ("cli", "platform")


def feedback_routes_to_official(source, skill_scope, feedback_kind) -> bool:
    """反馈是否按「官方技能仓」路由（唯一判定口径）。

    官方技能 / CLI / 平台（项目自身组件）反馈一律进官方技能仓，与反馈所属仓库无关；
    其余（repo/user 技能类、source='user'）按反馈所属仓库路由。官方支路的 issue_url
    由转换器建出官方单后回写，不能预填当前任务 Issue —— 建单写链接、待转换互斥与
    只读回填都据此判定，避免各处口径分叉。
    """
    is_user = (source or "agent") == "user"
    scope = (skill_scope or "").lower()
    kind = (feedback_kind or "").lower()
    return (not is_user) and (scope in _OFFICIAL_FEEDBACK_SCOPES
                              or kind in _OFFICIAL_FEEDBACK_KINDS)


def get_dispatch_aggregate_comment(dispatch_id: str, terminal_status: str,
                                   revision: int = 0) -> int:
    """组织下派聚合评论是否已写（按 revision；0=取最新 revision）。"""
    where = "dispatch_id=%s"
    params: tuple = (str(dispatch_id),)
    if revision:
        where += " AND revision=%s"
        params += (int(revision),)
    row = fetch_one(
        "grape_t_org_dispatch_closure", ["comment_posted"],
        where, params, order_by="revision DESC",
    )
    return int(row[0] or 0) if row else 0


def mark_dispatch_aggregate_comment(dispatch_id: str, terminal_status: str,
                                    revision: int = 0) -> None:
    """记录组织下派聚合评论已写（closure 台账；按 revision 幂等）。"""
    with _mgmt_cursor(write=True) as c:
        if revision:
            c.execute(
                "UPDATE grape_t_org_dispatch_closure SET comment_posted=1, "
                "updated_at=datetime('now') WHERE dispatch_id=? AND revision=?",
                (str(dispatch_id), int(revision)),
            )
        else:
            c.execute(
                "UPDATE grape_t_org_dispatch_closure SET comment_posted=1, "
                "updated_at=datetime('now') WHERE dispatch_id=?",
                (str(dispatch_id),),
            )


def list_user_ids_by_open_id(open_id: str) -> list[str]:
    rows = fetch_rows("unified_user_mapping", ["user_id"], "feishu_open_id=%s", (open_id,))
    return [r[0] for r in rows]


def get_feishu_open_id(user_id: str) -> str:
    row = fetch_one("unified_user_mapping", ["feishu_open_id"], "user_id=%s", (user_id,))
    return (row[0] or "") if row else ""


def list_all_user_ids() -> list[str]:
    """去重后的全部 user_id（insight 告警分发用）。"""
    rows = fetch_rows("unified_user_mapping", ["user_id"])
    return sorted({r[0] for r in rows if r[0]})


def list_baseline_knowledge_files(repo_key: str) -> list[tuple]:
    """基线知识（scope='baseline'）的 (file_path, obs_key)，按 id 倒序。"""
    return fetch_rows(
        "agent_shared_knowledge", ["file_path", "obs_key"],
        "repo_key=%s AND scope='baseline' AND obs_key<>'' AND obs_key IS NOT NULL AND archived=0",
        (repo_key,), "id DESC",
    )


def list_knowledge_obs_keys(repo_key: str, scope: str, agent_type: str, issue_num: int) -> list[str]:
    """按（仓库/scope/agent/issue）取非空 obs_key（事件清理时删对象用）。"""
    rows = fetch_rows(
        "agent_shared_knowledge", ["obs_key"],
        "repo_key=%s AND scope=%s AND agent_type=%s AND issue_num=%s "
        "AND obs_key<>'' AND obs_key IS NOT NULL",
        (repo_key, scope, agent_type, issue_num), "id DESC",
    )
    return [r[0] for r in rows if r[0]]


def get_autopilot_task_brief(task_id: int) -> tuple | None:
    """取自动化任务 (repo_key, name)；不存在返回 None（跨域 JOIN 拆解用）。"""
    row = fetch_one("autopilot_tasks", ["repo_key", "name"], "id=%s", (int(task_id),))
    return tuple(row) if row else None


def mark_default_featured(names: list[str]) -> int:
    """把指定 official 场景标记为精选（幂等：已精选的行重复更新无副作用）。"""
    names = [n for n in (names or []) if n]
    if not names:
        return 0
    ph = ", ".join(["%s"] * len(names))
    sql = (f"UPDATE scene_market SET is_featured=1, updated_at=NOW() "
           f"WHERE name IN ({ph}) AND source='official' AND is_active=1")
    with db_registry.cursor("mgmt") as c:
        c.execute(sql, tuple(names))
        return int(c.rowcount or 0)


_SCENE_CONTENT_COLS = (
    "display_name", "version", "description", "market_description", "icon", "category_id",
    "cat_l1_id", "cat_l2_id",
    "recommended_template", "nodes_json", "onboarding", "tags", "author", "content_hash",
    "obs_icon_key", "preset_custom_fields",
)

#: 场景内容字段的旧键名 → 列名（runtime 场景同步沿用 market_desc / tags_str 两个历史键）
_SCENE_FIELD_ALIASES: dict[str, str] = {
    "market_desc": "market_description",
    "tags_str": "tags",
}
_SCENE_REQUIRED = ("name", "source", "scope")

#: 分类列（Issue #3796）：内容 hash 未变时仍需比对的回填列
_SCENE_CATEGORY_COLS = ("cat_l1_id", "cat_l2_id", "category_id")


def _scene_category_backfill_cols(payload: dict[str, Any], old_category_id: int,
                                  old_l1: int, old_l2: int) -> list[str]:
    """内容未变（content_hash 相同）时仍需落库的分类列（Issue #3796）。

    同步侧解析出的分类目标可能因 legacy 别名 / 字典收敛而与库内旧值不同；hash 幂等层
    若直接 skipped，存量行分类就永不停更（PR #1982 审查 Required）。这里只挑出
    「目标明确且与库内不同」的分类列，由调用方执行一次窄 UPDATE（不碰内容列）。

    未命中语义不变（Skill/场景同一契约，Issue #2761）：分类列缺席或目标为 0 一律视为
    「保留库内旧值」；`cat_l1_id` 沿用 `sync_category_target`（一级变更且来源未给二级时
    重置旧二级），并在 payload 上就地写回收敛后的目标，供 UPDATE 取用。
    """
    changed: list[str] = []
    if "cat_l1_id" in payload:
        from src.kernel.category import sync_category_target  # noqa: PLC0415
        l1, l2 = sync_category_target(payload.get("cat_l1_id"), payload.get("cat_l2_id"),
                                      old_l1, old_l2)
        payload["cat_l1_id"], payload["cat_l2_id"] = l1, l2
        if int(l1 or 0) != int(old_l1 or 0):
            changed.append("cat_l1_id")
        if int(l2 or 0) != int(old_l2 or 0):
            changed.append("cat_l2_id")
    new_category_id = int(payload.get("category_id") or 0)
    if new_category_id and new_category_id != int(old_category_id or 0):
        changed.append("category_id")
    # 列序固定（_SCENE_CATEGORY_COLS）：UPDATE 的 SET/参数顺序不随分支顺序漂移
    return [col for col in _SCENE_CATEGORY_COLS if col in changed]


def _scene_where(scene_id: str | None, row_id: int | None, repo_key: str | None):
    """按（scene_id / id / repo_key 组合）定位场景行，返回 (where, params)。"""
    parts, params = [], []
    if row_id is not None:
        parts.append("id=%s"); params.append(int(row_id))
    if scene_id:
        parts.append("scene_id=%s"); params.append(scene_id)
    if repo_key:
        parts.append("repo_key=%s"); params.append(repo_key)
    if not parts:
        raise ValueError("必须给 scene_id / id / repo_key 之一")
    return " AND ".join(parts), tuple(params)


def set_scene_deploy_url(deploy_url: str, scene_id: str | None = None, row_id: int | None = None,
                         repo_key: str | None = None, require_active: bool = False) -> int:
    """更新场景部署地址（幂等：值相同则 0 行变更）。

    require_active=True 时只改 `is_active=1` 的场景行 —— 与 SRE 收尾登记
    （event_pipeline.register_scene_deploy_url）原 SQL 的 where 口径一致。
    """
    where, params = _scene_where(scene_id, row_id, repo_key)
    if require_active:
        where += " AND is_active=1"
    with db_registry.cursor("mgmt") as c:
        c.execute(f"UPDATE devops_pipeline_scene SET deploy_url=%s WHERE {where}",
                  (deploy_url,) + params)
        return int(c.rowcount or 0)


def set_scene_nodes(nodes_json: str, scene_id: str | None = None, row_id: int | None = None,
                    repo_key: str | None = None, expected_hash: str | None = None) -> dict[str, Any]:
    """更新场景节点（内容哈希幂等；可带 expected_hash 防并发覆盖）。

    返回 {"action": updated|skipped|mismatch, "changed": n, "hash": ...}
    """
    import hashlib

    new_hash = hashlib.sha1(nodes_json.encode("utf-8")).hexdigest()[:12]
    where, params = _scene_where(scene_id, row_id, repo_key)
    with db_registry.cursor("mgmt") as c:
        c.execute(f"SELECT nodes_json FROM devops_pipeline_scene WHERE {where} LIMIT 1", params)
        row = c.fetchone()
        if row is None:
            return {"action": "mismatch", "changed": 0, "hash": new_hash}
        old_raw = row[0] or ""
        old_hash = hashlib.sha1(old_raw.encode("utf-8")).hexdigest()[:12] if old_raw else ""
        if old_hash == new_hash:
            return {"action": "skipped", "changed": 0, "hash": new_hash}
        if expected_hash and old_hash != expected_hash:
            return {"action": "mismatch", "changed": 0, "hash": new_hash}
        c.execute(f"UPDATE devops_pipeline_scene SET nodes_json=%s, updated_at=NOW() WHERE {where}",
                  (nodes_json,) + params)
        # Issue #3582 复审（#202444109 AC4）：节点写路径立即失效 pipeline 配置缓存，
        # 保证 scenes detail 与 a2a handoff 同步读到新节点（不再依赖 60s TTL 兜底）。
        # 进程内立即生效；跨进程读侧最多 60s TTL 陈旧（与 create/update 同口径）。
        try:
            from src.domains.mgmt.pipeline_config import invalidate_scene_cache
            invalidate_scene_cache(scene_id or "", repo_key or "")
        except Exception as exc:  # Issue #3582: explicit trace, no silent swallow (ratchet)
            log.warning("scene_nodes_write invalidate_scene_cache failed: %s", exc)
        return {"action": "updated", "changed": int(c.rowcount or 0), "hash": new_hash}


# ---------- 用户映射 / 外部身份写原语（P3-5c，均为 runtime/IM 代码写 mgmt 基表） ----------

def upsert_user_mapping_feishu(user_id: str, open_id: str, feishu_name: str, app_id: str) -> dict[str, Any]:
    """建行（INSERT IGNORE）+ 回写飞书三元组（open_id/name/app_id），与原实现两条 SQL 等价。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("INSERT IGNORE INTO unified_user_mapping (user_id) VALUES (%s)", (str(user_id),))
        created = int(c.rowcount or 0)
        c.execute("UPDATE unified_user_mapping SET feishu_open_id=%s, feishu_name=%s, app_id=%s, "
                  "updated_at=NOW() WHERE user_id=%s",
                  (open_id, feishu_name, app_id, str(user_id)))
        return {"action": "updated", "created": created, "changed": int(c.rowcount or 0)}


def clear_user_mapping_feishu(user_id: str = "", app_id: str = "") -> int:
    """清空飞书映射（user_id 或 app_id 二选一定位；两者都给则同时约束）。返回变更行数。"""
    if not user_id and not app_id:
        raise ValueError("user_id / app_id 至少给一个")
    sets = "feishu_open_id='', feishu_name='', app_id='', updated_at=NOW()"
    if app_id and not user_id:
        # app 释放：条件里必须带 app_id（原 SQL 同）
        sql = f"UPDATE unified_user_mapping SET {sets} WHERE app_id=%s"
        params: tuple = (app_id,)
    else:
        sql = f"UPDATE unified_user_mapping SET {sets} WHERE user_id=%s"
        params = (str(user_id),)
    with db_registry.cursor("mgmt") as c:
        c.execute(sql, params)
        return int(c.rowcount or 0)


def set_user_mapping_nickname(user_id: str, nickname: str) -> dict[str, Any]:
    """建行（INSERT IGNORE）+ 更新 gitcode_nickname。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("INSERT IGNORE INTO unified_user_mapping (user_id) VALUES (%s)", (str(user_id),))
        created = int(c.rowcount or 0)
        c.execute("UPDATE unified_user_mapping SET gitcode_nickname=%s, updated_at=NOW() "
                  "WHERE user_id=%s", (nickname or "", str(user_id)))
        return {"action": "updated", "created": created, "changed": int(c.rowcount or 0)}


def delete_feishu_onboard_task(app_id: str) -> int:
    """删除该 app 的飞书扫码接入任务（含 app_secret/qr_url 敏感数据）。"""
    if not app_id:
        return 0
    with db_registry.cursor("mgmt") as c:
        c.execute("DELETE FROM feishu_onboard_task WHERE app_id=%s", (app_id,))
        return int(c.rowcount or 0)


def mark_external_identity_expired(grape_user_id: str, provider: str) -> int:
    """凭据失效：external_identities.status 1 → 4（只改 status=1 的行，与原 SQL 同）。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE external_identities SET status=4 "
                  "WHERE grape_user_id=%s AND provider=%s AND status=1",
                  (str(grape_user_id), provider))
        return int(c.rowcount or 0)


# ---------- 巡检任务写原语（P3-5d；autopilot_tasks 是 mgmt 基表） ----------

def set_autopilot_run_info(task_id: int, last_run_at: str, next_run_at: str) -> int:
    """更新巡检任务的运行时间（updated_at 与原实现一致，取 last_run_at）。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE autopilot_tasks SET last_run_at=%s, next_run_at=%s, updated_at=%s "
                  "WHERE id=%s", (last_run_at, next_run_at, last_run_at, int(task_id)))
        return int(c.rowcount or 0)


def set_autopilot_engine_ids(task_id: int, engine_runtime_ids_json: str) -> int:
    """更新巡检任务绑定的引擎列表（JSON 字符串，原样写回）。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE autopilot_tasks SET engine_runtime_ids=%s WHERE id=%s",
                  (engine_runtime_ids_json, int(task_id)))
        return int(c.rowcount or 0)


def set_autopilot_failure_state(task_id: int, consecutive_failures: int, last_error_code: str,
                                offline_since: str, backoff_until: str, circuit_paused: int,
                                updated_at: str) -> int:
    """Issue #3800：写入环境性失败的退避/熔断状态（同一条 UPDATE 推进运行时间）。

    `autopilot_tasks` 归 mgmt；runtime 调度器经 `cross_write` 意图通道调用本原语。
    幂等语义：整行状态覆盖（同值重复执行 0 行变更），调用方可安全重试。
    `backoff_until` 同时作为 `next_run_at`（对外展示「下次预计运行时间」即退避截止）。
    """
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE autopilot_tasks SET last_run_at=%s, next_run_at=%s, "
                  "consecutive_failures=%s, last_error_code=%s, offline_since=%s, "
                  "backoff_until=%s, circuit_paused=%s, updated_at=%s WHERE id=%s",
                  (updated_at, backoff_until or "", int(consecutive_failures or 0),
                   last_error_code or "", offline_since or "", backoff_until or "",
                   1 if circuit_paused else 0, updated_at, int(task_id)))
        return int(c.rowcount or 0)


def clear_autopilot_failure_state(task_id: int, next_run_at: str, updated_at: str) -> int:
    """Issue #3800：清空退避/熔断状态（引擎恢复后自愈续跑），只推进 `next_run_at`。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE autopilot_tasks SET next_run_at=%s, consecutive_failures=0, "
                  "last_error_code='', offline_since='', backoff_until='', circuit_paused=0, "
                  "updated_at=%s WHERE id=%s",
                  (next_run_at or "", updated_at, int(task_id)))
        return int(c.rowcount or 0)


# ---------- 知识库写原语（P3-5b：agent_shared_knowledge / scene_knowledge_ref / scene_skill_ref） ----------

def upsert_baseline_knowledge(repo_key: str, display_name: str, description: str,
                              file_path: str, obs_key: str, content_hash: str) -> dict[str, Any]:
    """baseline 知识 upsert（定位 repo_key + scope='baseline' + name + archived=0）。

    与 `runtime/project_info/builder._write_to_obs` 原 SQL 等价；返回 {"action","id"}，
    id 供 `scene_knowledge_ref` 关联使用（原实现同样依赖 lastrowid / 命中行 id）。
    """
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT id FROM agent_shared_knowledge "
                  "WHERE repo_key=%s AND scope='baseline' AND name=%s AND archived=0 LIMIT 1",
                  (repo_key, display_name))
        row = c.fetchone()
        if row:
            kid = int(row[0])
            c.execute("UPDATE agent_shared_knowledge SET status='accepted', obs_key=%s, "
                      "content_hash=%s, created_by='system', source='system', name=%s, "
                      "description=%s WHERE id=%s",
                      (obs_key, content_hash, display_name, description, kid))
            return {"action": "updated", "id": kid, "changed": int(c.rowcount or 0)}
        c.execute("INSERT INTO agent_shared_knowledge "
                  "(scope, repo_key, agent_type, issue_num, file_path, status, obs_key, "
                  "content_hash, created_by, source, name, description) "
                  "VALUES ('baseline', %s, '', 0, %s, 'accepted', %s, %s, 'system', 'system', %s, %s)",
                  (repo_key, file_path, obs_key, content_hash, display_name, description))
        return {"action": "inserted", "id": int(c.lastrowid or 0), "changed": 1}


def ensure_scene_knowledge_ref(knowledge_id: int, scene_id: str = "", agent_type: str = "",
                               issue_num: int = 0, created_by: str = "system") -> int:
    """幂等建立 scene_knowledge_ref 关联（INSERT IGNORE），返回 1=新建 / 0=已存在。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("INSERT IGNORE INTO scene_knowledge_ref "
                  "(knowledge_id, scene_id, agent_type, issue_num, enabled, created_by) "
                  "VALUES (%s, %s, %s, %s, 1, %s)",
                  (int(knowledge_id), scene_id, agent_type, native_issue_number(issue_num), created_by))
        return int(c.rowcount or 0)


def delete_event_knowledge(repo_key: str, scope: str, agent_type: str, issue_num: int) -> dict[str, int]:
    """删除某事件的知识记录：先按 knowledge_id 删 ref，再删主表（顺序与原实现一致）。"""
    with db_registry.cursor("mgmt") as c:
        params = (repo_key, scope, agent_type, native_issue_number(issue_num))
        c.execute("SELECT id FROM agent_shared_knowledge WHERE repo_key=%s AND scope=%s "
                  "AND agent_type=%s AND issue_num=%s", params)
        kids = [int(r[0]) for r in c.fetchall()]
        refs_deleted = 0
        if kids:
            ph = ",".join(["%s"] * len(kids))
            c.execute(f"DELETE FROM scene_knowledge_ref WHERE knowledge_id IN ({ph})", tuple(kids))
            refs_deleted = int(c.rowcount or 0)
        c.execute("DELETE FROM agent_shared_knowledge WHERE repo_key=%s AND scope=%s "
                  "AND agent_type=%s AND issue_num=%s", params)
        return {"knowledge": len(kids), "refs_deleted": refs_deleted,
                "rows_deleted": int(c.rowcount or 0)}


def replace_scene_skill_ref(scene_id: int, refs: list[dict[str, Any]]) -> dict[str, int]:
    """重建某场景的技能引用：先删该 scene_id 全部，再 INSERT IGNORE 逐条（幂等）。

    refs: [{"skill_id": int, "skill_name": str}]
    """
    with db_registry.cursor("mgmt") as c:
        c.execute("DELETE FROM scene_skill_ref WHERE scene_id=%s", (int(scene_id),))
        deleted = int(c.rowcount or 0)
        inserted = 0
        for r in refs or []:
            c.execute("INSERT IGNORE INTO scene_skill_ref (scene_id, skill_id, skill_name) "
                      "VALUES (%s, %s, %s)",
                      (int(scene_id), int(r.get("skill_id") or 0), str(r.get("skill_name") or "")))
            inserted += int(c.rowcount or 0)
        return {"deleted": deleted, "inserted": inserted}


def upsert_scene_content(name: str, payload: dict[str, Any], source: str = "official",
                         scope: str = "official", repo_key: str = "", source_user_id: str = "") -> dict[str, Any]:
    """写入场景内容（只写内容列，**绝不触碰 is_active / is_featured**）。

    返回 {"action": inserted|updated|skipped|backfilled, "id": ..., "changed": n}。
    幂等：payload 的 content_hash 与库内一致时不写内容列；但分类目标与库内不同时
    执行一次窄 UPDATE（只动分类列）并返回 backfilled（Issue #3796）。
    """
    # 历史键名（market_desc / tags_str）先映射成列名，否则这两列会被静默丢掉
    payload = {_SCENE_FIELD_ALIASES.get(k, k): v for k, v in (payload or {}).items()}
    cols = [c for c in _SCENE_CONTENT_COLS if c in payload]
    with db_registry.cursor("mgmt") as cur:
        cur.execute("SELECT id, content_hash, tags, cat_l1_id, cat_l2_id, category_id "
                    "FROM scene_market WHERE name=%s AND source=%s LIMIT 1", (name, source))
        row = cur.fetchone()
        if row:
            sid, old_hash, old_tags = row[0], (row[1] or ""), (row[2] or "")
            old_l1, old_l2 = (row[3] if len(row) > 3 else 0), (row[4] if len(row) > 4 else 0)
            old_cat = row[5] if len(row) > 5 else 0
            if payload.get("content_hash") and payload.get("content_hash") == old_hash:
                # Issue #3796：内容未变不等于分类可停更——只回填分类列，不动内容列
                backfill = _scene_category_backfill_cols(payload, old_cat, old_l1, old_l2)
                if not backfill:
                    return {"action": "skipped", "id": sid, "changed": 0}
                sets = ", ".join(f"{col}=%s" for col in backfill)
                cur.execute(f"UPDATE scene_market SET {sets}, updated_at=NOW() WHERE id=%s",
                            tuple(payload[col] for col in backfill) + (sid,))
                return {"action": "backfilled", "id": sid, "changed": int(cur.rowcount or 0),
                        "backfilled": backfill}
            if not cols:
                return {"action": "skipped", "id": sid, "changed": 0}
            if "tags" in payload:
                # Issue #2761：同步写入只补 auto 标签，保留人工(manual)标签
                from src.kernel.tags import encode_tags, merge_tags  # noqa: PLC0415
                payload["tags"] = encode_tags(merge_tags(old_tags, payload["tags"]))
            if "cat_l1_id" in payload:
                # Issue #2761：一级未变且来源未给二级时保留旧二级（未命中不覆盖旧值）
                from src.kernel.category import sync_category_target  # noqa: PLC0415
                payload["cat_l1_id"], payload["cat_l2_id"] = sync_category_target(
                    payload.get("cat_l1_id"), payload.get("cat_l2_id"), old_l1, old_l2)
                if "cat_l2_id" not in cols:
                    cols.append("cat_l2_id")
            sets = ", ".join(f"{c}=%s" for c in cols)
            cur.execute(f"UPDATE scene_market SET {sets}, updated_at=NOW() WHERE id=%s",
                        tuple(payload[c] for c in cols) + (sid,))
            return {"action": "updated", "id": sid, "changed": int(cur.rowcount or 0)}
        # 插入：只带白名单里出现的列 + 定位列
        insert_cols = ["name", "source", "scope"] + cols + ["repo_key", "source_user_id"]
        values = [name, source, scope] + [payload[c] for c in cols] + [repo_key or None, source_user_id or None]
        ph = ", ".join(["%s"] * len(insert_cols))
        cur.execute(f"INSERT INTO scene_market ({', '.join(insert_cols)}) VALUES ({ph})", tuple(values))
        return {"action": "inserted", "id": int(cur.lastrowid or 0), "changed": 1}


def set_scene_icon(name: str, obs_icon_key: str, source: str = "official") -> int:
    """单独设置场景图标（OBS 上传成功后调用），幂等。"""
    with db_registry.cursor("mgmt") as cur:
        cur.execute("UPDATE scene_market SET obs_icon_key=%s, updated_at=NOW() "
                    "WHERE name=%s AND source=%s", (obs_icon_key, name, source))
        return int(cur.rowcount or 0)


def get_official_scene_id(scene_name: str) -> Any:
    """按场景名取 official 模板的 id（无则 None）。"""
    row = fetch_one("scene_market", ["id"], "name=%s AND source='official'", (scene_name,))
    return row[0] if row else None


def category_dict_rows(scope: str = "") -> list[dict[str, Any]]:
    """统一分类字典（Issue #2761）：供 runtime 同步层按 slug 解析分类，不直接读 mgmt 表。"""
    scope = (scope or "").strip().lower()
    sql = ("SELECT id, parent_id, level, name, slug, applies_to FROM grape_t_category_dict "
           "WHERE is_active=1")
    params: list[Any] = []
    if scope in ("scene", "skill"):
        sql += " AND applies_to IN ('both', ?)"
        params.append(scope)
    sql += " ORDER BY level, parent_id, id"
    with _any_cursor() as c:
        c.execute(sql, tuple(params))
        return [{"id": int(r[0]), "parent_id": int(r[1] or 0), "level": int(r[2] or 1),
                 "name": r[3], "slug": r[4] or "", "applies_to": r[5] or "both"}
                for r in (c.fetchall() or [])]


def category_dict_active_map(scope: str = "") -> dict[str, dict[str, Any]]:
    """slug → {id, level, parent_id}（同步层用）。"""
    return {r["slug"]: {"id": r["id"], "level": r["level"], "parent_id": r["parent_id"]}
            for r in category_dict_rows(scope) if r.get("slug")}


def count_rows(table: str, where: str = "", params: tuple = ()) -> int:
    """计数（表必须在白名单内；不支持任意列表达式，只有 COUNT(*)。"""
    if table not in _TABLES:
        raise ValueError(f"table '{table}' 未在 mgmt lib 允许列表内")
    sql = f"SELECT COUNT(*) FROM {table}" + (f" WHERE {where}" if where else "")
    with db_registry.cursor("mgmt") as c:
        c.execute(sql, params)
        row = c.fetchone()
        return int(row[0]) if row else 0


def count_official_scenes(featured_only: bool = False) -> int:
    where = "source='official' AND is_active=1"
    if featured_only:
        where += " AND is_featured=1"
    return count_rows("scene_market", where)


def list_enabled_autopilot_tasks() -> list[tuple]:
    """启用中的自动化任务（调度器用），列序与 scheduler 原查询一致。"""
    return fetch_rows(
        "autopilot_tasks",
        ["id", "name", "repo_key", "agent_type", "instruction", "skill_name",
         "cron", "max_retry", "created_by", "engine_runtime_ids", "custom_fields", "work_branch"],
        "enabled=1", (),
    )


def get_account_id_by_username(username: str) -> str | None:
    """按用户名（大小写不敏感）取账号 id。

    注意：grape_accounts.id 是 **UUID 字符串**（不是自增整数），因此返回 str。
    """
    if not username:
        return None
    row = fetch_one("grape_accounts", ["id"], "username_lower=LOWER(%s)", (username,))
    if row is None:
        row = fetch_one("grape_accounts", ["id"], "LOWER(username)=LOWER(%s)", (username,))
    return str(row[0]) if row and row[0] not in (None, "") else None


def account_auth_row(username: str, conn: Any = None) -> tuple | None:
    """按注册名（大小写不敏感，仅 status=1）取 (id, nickname)。

    conn 非空 → 在调用方连接上执行（单库 / 视图期，kernel 传入本进程库）；
    None → 走 mgmt 自有 DSN（三库独立）。不存在返回 None。
    """
    if not username:
        return None
    sql = ("SELECT id, nickname FROM grape_accounts "
           "WHERE LOWER(username)=LOWER(?) AND status=1 LIMIT 1")
    if conn is not None:
        return conn.execute(sql, (username,)).fetchone()
    with db_registry.cursor("mgmt") as c:
        c.execute(sql.replace("?", "%s"), (username,))
        return c.fetchone()


def get_account_username_by_id(account_id: str) -> str:
    """按账号 id（UUID 字符串）取用户名；不存在返回空串。"""
    if not account_id:
        return ""
    row = fetch_one("grape_accounts", ["username"], "id=%s", (str(account_id),))
    return (row[0] or "") if row else ""


def find_repo_key_in(candidates: list[str]) -> str | None:
    """在候选 repo_key 中找出库里实际存在的那个（跨平台前缀兼容）。"""
    cands = [c for c in (candidates or []) if c]
    if not cands:
        return None
    ph = ", ".join(["%s"] * len(cands))
    rows = fetch_rows("managed_repos", ["repo_key"], f"repo_key IN ({ph})", tuple(cands), "", 1)
    return rows[0][0] if rows else None


def list_alert_user_ids(limit: int = 200) -> list[int]:
    """告警收件人：有 feishu_open_id 且 user_id 有效的用户（去重、截断）。"""
    rows = fetch_rows(
        "unified_user_mapping", ["user_id"],
        "feishu_open_id<>'' AND user_id IS NOT NULL AND user_id<>'' AND user_id<>'0'",
        (), "", limit,
    )
    out: list[int] = []
    for r in rows:
        try:
            out.append(int(r[0]))
        except Exception as _e:
            log.debug(f"src/domains/mgmt/public/__init__.py best-effort skipped: {_e}")
            continue
    return sorted(set(out))


def get_user_id_by_mapping_column(column: str, value: str) -> str | None:
    """按映射列（gitcode_user / github_login / feishu_open_id …）反查 user_id。"""
    row = fetch_one(
        "unified_user_mapping", ["user_id"],
        f"{column}=%s AND {column}<>'' AND user_id<>'' AND user_id<>'0'",
        (value,),
    )
    return str(row[0]) if row and row[0] else None


# ---------- P2 服务接口补齐（N6/N8/N9/N10） ----------

# N6：仓库公开字段白名单（**不含任何 token/secret 明文**）
_REPO_PUBLIC_COLS = ("repo_key", "repo_owner", "repo_name", "full_name", "webhook_id",
                     "dev_scene", "host_status", "bot_username", "org_id", "deploy_url",
                     "bot_token_status", "host_vcs_username", "created_at", "is_admin")


def repo_bundle(repo_key: str) -> dict[str, Any]:
    """仓库配置 + 凭据状态 + webhook 配置 + 场景，一次返回（N6）。

    凭据只返回「有/无」，不返回明文；替代 runtime 侧 3 次单点调用。
    """
    row = fetch_one("managed_repos", list(_REPO_PUBLIC_COLS), "repo_key=%s", (repo_key,))
    if not row:
        return {}
    out: dict[str, Any] = dict(zip(_REPO_PUBLIC_COLS, row))
    secret_cols = ("gitcode_webhook_token", "webhook_secret", "bot_gitcode_token",
                   "bot_github_token", "github_webhook_token")
    flags = fetch_one("managed_repos", list(secret_cols), "repo_key=%s", (repo_key,))
    if flags:
        out["credentials"] = {c: bool(flags[i]) for i, c in enumerate(secret_cols)}
        out["credentials"] = {k.replace("_token", "").replace("has_", ""): v
                              for k, v in out["credentials"].items()}
    else:
        out["credentials"] = {}
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT scene_id, name, is_active FROM devops_pipeline_scene "
                  "WHERE repo_key=%s AND is_active=1 ORDER BY name", (repo_key,))
        out["scenes"] = [{"scene_id": r[0], "name": r[1] or r[0], "is_active": r[2]}
                         for r in c.fetchall()]
    return out


_ACCOUNT_PUBLIC_COLS = ("id", "username", "nickname", "status")


def get_account_public(account_id: str) -> dict[str, Any] | None:
    """账号只读（N8）：仅 id/username/display_name/status/org_id，禁止口令列。"""
    row = fetch_one("grape_accounts", list(_ACCOUNT_PUBLIC_COLS), "id=%s", (account_id,))
    if not row:
        return None
    out = {"id": row[0], "username": row[1], "display_name": row[2] or row[1],
           "status": row[3], "org_id": None}
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT org_id FROM org_member WHERE user_id=%s ORDER BY org_id LIMIT 1",
                  (account_id,))
        org = c.fetchone()
        out["org_id"] = org[0] if org else None
    return out


_KNOWLEDGE_PUBLIC_COLS = ("id", "name", "description", "scope", "repo_key", "agent_type",
                          "issue_num", "status", "updated_at", "content_hash", "obs_key",
                          "file_path")


def get_knowledge_entry(knowledge_id: int) -> dict[str, Any] | None:
    """知识条目（N9）：返回索引元数据；正文仍由 owner 域文件/对象存储读取。"""
    row = fetch_one("agent_shared_knowledge", list(_KNOWLEDGE_PUBLIC_COLS),
                    "id=%s", (int(knowledge_id),))
    if not row:
        return None
    out: dict[str, Any] = dict(zip(_KNOWLEDGE_PUBLIC_COLS, row))
    out["display_name"] = out.get("name") or ""
    out["has_content"] = bool(out.pop("obs_key", "") or out.get("file_path"))
    return out


# N10：平台 → unified_user_mapping 列（新增平台必须在此登记）
_MAPPING_COLUMNS = {
    "feishu": "feishu_open_id",
    "gitcode": "gitcode_user",
    "github": "github_login",
    "dingtalk": "dingtalk_user_id",
}


def user_mapping_batch(keys: list[dict[str, Any]], limit: int = 200) -> list[dict[str, Any]]:
    """批量外部身份 → grape user_id（N10）；批量 ≤ 200 键，保序返回。"""
    keys = list(keys or [])[: max(1, min(int(limit), 200))]
    out: list[dict[str, Any]] = []
    by_platform: dict[str, list[str]] = {}
    for k in keys:
        platform = str((k or {}).get("platform") or "").strip().lower()
        external = str((k or {}).get("external_id") or "").strip()
        by_platform.setdefault(platform, []).append(external)
    found: dict[tuple[str, str], str] = {}
    for platform, values in by_platform.items():
        column = _MAPPING_COLUMNS.get(platform)
        if not column:
            continue
        values = [v for v in dict.fromkeys(values) if v]
        if not values:
            continue
        marks = ",".join(["%s"] * len(values))
        sql = (f"SELECT {column}, user_id FROM unified_user_mapping "
               f"WHERE {column} IN ({marks}) AND user_id IS NOT NULL AND user_id NOT IN ('', '0')")
        with db_registry.cursor("mgmt") as c:
            c.execute(sql, tuple(values))
            for ext, uid in c.fetchall():
                found.setdefault((platform, ext), uid)
    for k in keys:
        platform = str((k or {}).get("platform") or "").strip().lower()
        external = str((k or {}).get("external_id") or "").strip()
        uid = found.get((platform, external))
        out.append({"platform": platform, "external_id": external,
                    "user_id": uid, "matched": bool(uid)})
    return out


def health() -> dict[str, Any]:
    try:
        with db_registry.cursor("mgmt") as c:
            c.execute("SELECT COUNT(*) FROM managed_repos")
            n = c.fetchone()[0]
        return {"ok": True, "managed_repos": n, "dsn_configured": bool(db_registry.dsn_of("mgmt"))}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:160], "dsn_configured": bool(db_registry.dsn_of("mgmt"))}


__all__ = ['get_node_by_tag', 'installation_active_row', 'installation_config_by_app', 'installation_activate', 'installation_revoke', 'installation_active_configs', 'installation_set_config', 'installation_active_installs', "unified_user_mapping_ddl", "available", "fetch_rows", "fetch_one", "get_repo_field", "get_repo_org_id",
           "list_user_ids_by_open_id", "get_feishu_open_id", "list_all_user_ids",
           "find_repo_key_in", "list_alert_user_ids", "get_user_id_by_mapping_column",
           "get_account_id_by_username", "get_account_username_by_id",
           "nicknames_by_usernames",
           # 需求中心（runtime/issues_center）外域读：仓库镜像 + 平台登录名（任意拓扑）
           "mapping_user_id_preferring_account", "platform_login_by_user_id_any",
           "repo_key_exists_any", "repo_keys_existing_any",
           # 用户映射（unified_user_mapping）双拓扑读写薄封装（conn=None → 自有 DSN）
           "resolve_feishu_open_id", "list_user_mappings", "list_feishu_name_open_id_pairs",
           "bind_feishu_mapping_row", "sync_user_mapping", "ensure_user_mapping_schema",
           # 飞书通道列（runtime/im/channel_directory 调用；任意拓扑）
           "write_back_feishu_identity", "feishu_open_id_by_user",
           "user_mapping_row_by_open_id", "feishu_open_id_by_platform_column",
           "clear_feishu_by_app", "clear_feishu_by_user", "set_gitcode_nickname_any",
           "upsert_scene_content", "set_scene_icon", "set_scene_deploy_url", "set_scene_nodes", "mark_default_featured", "list_baseline_knowledge_files", "list_knowledge_obs_keys",
           "category_dict_rows", "category_dict_active_map",
           "get_official_scene_id", "count_rows", "count_official_scenes", "list_enabled_autopilot_tasks", "get_autopilot_task_brief",
           # P2 服务接口补齐（N6/N8/N9/N10）
           "repo_bundle", "get_account_public", "get_knowledge_entry", "user_mapping_batch",
           # W2 渠道写原语
           "acquire_channel_lease", "renew_channel_lease", "release_channel_lease",
           # 渠道租约只读（runtime/im/outbox 归属过滤；任意拓扑）
           "lease_owner_by_key", "lease_owned_installations_by_owner", "live_channel_lease_owners",
           "release_all_leases", "claim_inbound_dedup", "upsert_channel_installation",
           "upsert_chat_session_binding", "upsert_sender_identity",
           "add_event_action_filter", "update_event_action_filter",
           "delete_event_action_filter",
           # W3 派生写
           "add_user_feedback", "save_inbound_message", "upsert_outbound_card",
           # 任意拓扑具名查询（`?` 占位符；runtime/kernel 读 mgmt 表不再留兜底 SQL）
           "read_one_any", "read_all_any", "exec_any",
           # 审计流水（insight/observability/events_view 的 L2 audit 来源；任意拓扑）
           "audit_recent_rows",
           "mapping_user_id_by_column", "account_id_by_platform_login",
           "repo_user_id_by_platform_login", "first_join_user_id_by_repo",
           "user_repo_keys_by_username",
           "list_active_scene_nodes", "list_active_scene_bindings",
           "list_enabled_autopilot_engine_ids", "list_autopilot_engine_ids_nonempty",
           "set_autopilot_engine_ids_any",
           # 事件知识清理 / 账户名（runtime/routes/events.py；任意拓扑）
           "knowledge_obs_keys_scoped", "knowledge_ids_scoped",
           "delete_event_knowledge_any", "account_username_by_id_any",
           # autopilot 任务创建者解析（runtime/pipeline/account_env.py；任意拓扑）
           "user_account_username_by_id_any",
           # 渠道安装表解绑/回显（runtime/routes/chat.py；任意拓扑）
           "installation_other_refs_any", "installation_holders_any",
           "installation_user_channel_rows_any", "clear_user_mapping_feishu_any",
           "installation_repo_app_ids_any", "installation_repo_keys_by_app_any",
           # IM 通知扇出目标解析（runtime/im/notify.py；任意拓扑）
           "installation_user_active_rows_any", "installation_p2p_chat_ids_any",
           # 扫码换机器人：定位新安装 + 迁旧安装的身份绑定（runtime/im/engine_wiring）
           "installation_id_by_user_app_any", "sender_identities_by_installation",
           # 互动卡片台账（runtime/im/engine/outbound_cards.py；任意拓扑）
           "outbound_card_put_any", "outbound_card_chat_row_any",
           "delete_feishu_onboard_task_any",
           # IM 身份解析 / 巡检执行卡（runtime/im/handler_async.py；任意拓扑）
           "sender_identity_user_by_app_any", "installation_owner_by_app_any",
           # 安装枚举来源（runtime/im/engine/installations.py；任意拓扑）
           "installation_provider_rows_any",
           # 场景节点按行号覆写/读取（runtime/engine/scene_nodes_write.py；任意拓扑，游标可选）
           "scene_nodes_write_by_id", "scene_nodes_row_by_id_any",
           "autopilot_task_brief_any", "scene_names_by_repo_any",
           "autopilot_task_custom_fields_any",
           # 能效看板取数（insight/observability/efficiency.py；任意拓扑）
           "account_name_rows_by_ids", "scene_display_name_rows",
           # 巡检任务调度（runtime/engine/scheduler.py；任意拓扑）
           "autopilot_subscribers_any", "list_enabled_autopilot_tasks_any",
           "autopilot_task_row_any", "autopilot_task_last_run_any",
           "set_autopilot_run_info_any", "set_autopilot_dispatch_state_any",
           # Issue #3733：不可派发状态口径（常量 / 原因文案，runtime 调度器与 mgmt 路由共用）
           "AUTOPILOT_STATE_OK", "AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION",
           "AUTOPILOT_STATE_BLOCKED_PAYLOAD", "AUTOPILOT_STATE_BLOCKED_PAYLOAD_REPEAT",
           "AUTOPILOT_EMPTY_INSTRUCTION_REASON", "reason_for_state", "dispatch_reason",
           # 反馈状态联动（api/feedback_status.py；任意拓扑）
           "feedback_external_sync_page", "feedback_mark_status_if_live",
           "feedback_internal_sync_page", "feedback_apply_statuses",
           # 反馈 → Issue 转换（api/feedback_issue_converter.py；任意拓扑）
           "feedback_pending_conversions", "feedback_mark_converted",
           "feedback_claim_row", "feedback_release_claim", "feedback_list_claims",
           "feedback_mark_converted_from_claim", "feedback_bump_convert_fail",
           # 场景计数（api/session_store.py 首次托管判定；任意拓扑）
           "count_active_scenes_any",
           # 登录白名单判定（kernel/config.py；任意拓扑）
           "login_whitelist_count", "login_whitelist_row_match",
           "login_whitelist_legacy_column", "login_whitelist_legacy_column_match",
           # baseline 知识 upsert + 全局 ref（runtime/project_info/builder.py；任意拓扑）
           "upsert_baseline_knowledge_any", "ensure_baseline_knowledge_ref_any",
           # baseline 知识文件行 / 账号 id（runtime/engine/service.py；任意拓扑）
           "baseline_knowledge_files_any",
           "account_id_by_username_valid_any", "account_id_by_username_ci_any",
           "account_id_by_username_first_any",
           # OAuth 身份原值（api/deps.py 取 token / 预刷新判定；任意拓扑）
           "oauth_token_status_any", "token_expires_at_any", "stored_access_token_any",
           "mark_external_identity_expired_any",
           # Issue #6677：凭据级健康（401/403 回流 / 成功自愈 / 读取投影）
           "get_credential_health_any", "set_credential_health_any",
           "repo_credential_target_any", "record_repo_credential_failure_any",
           "record_repo_credential_success_any", "push_credential_health_any",
           # 事件动作过滤器启用规则（api/event_rule.py 的 L1 准入判定；任意拓扑）
           "event_action_filter_enabled_rows",
           # 流水线责任人展示（runtime/routes/pipeline.py；任意拓扑）
           "feishu_name_by_platform_column", "repo_bot_usernames_any",
           # 仓库所属 org（runtime/routes/tasks.py；任意拓扑：自有 DSN / 单库同一句）
           "repo_org_id_any",
           "health",
           # 组织下派快照读取口（A10 整改：runtime 引擎经 public 读取）
           "load_org_snapshot_files", "get_org_dispatch_snapshot",
           "org_dispatch_terminal_statuses", "pipeline_transition", "node_role",
           # A11 整改：runtime 处置权限闸跨域布尔出口（不直连 mgmt.user.db）
           "has_user_repo_row"]


# ---------- 命名查询白名单（P4 读路径：runtime 域代码读 mgmt 表） ----------
_READ_QUERIES: dict[str, str] = {
    "grape_user_id_by_external_id": (
        "SELECT ei.grape_user_id FROM external_identities ei "
        "WHERE ei.provider=%s AND ei.status=1 AND ei.external_id=%s LIMIT 1"),
    "grape_user_id_by_external_login": (
        "SELECT ei.grape_user_id FROM external_identities ei "
        "WHERE ei.provider=%s AND ei.external_login=%s AND ei.status=1 LIMIT 1"),
    "knowledge_id_baseline": (
        "SELECT id FROM agent_shared_knowledge "
        "WHERE repo_key=%s AND scope='baseline' AND name=%s AND archived=0 LIMIT 1"),
    "managed_repos_3564e6": "SELECT bot_username FROM managed_repos WHERE repo_key=%s AND bot_username!='' LIMIT 1",
    "managed_repos_e9a379": "SELECT org_id FROM managed_repos WHERE repo_key=%s ORDER BY org_id DESC LIMIT 1",
    "managed_repos_6f73d4": "SELECT repo_key FROM managed_repos WHERE repo_key=%s LIMIT 1",
    "managed_repos_b939bc": "SELECT repo_owner, repo_name FROM managed_repos WHERE repo_key=%s",
    "devops_pipeline_scene_9bcf48": "SELECT id, repo_key, scene_id, nodes_json FROM devops_pipeline_scene WHERE is_active=1",
    "devops_pipeline_scene_b5f6ee": "SELECT scene_id, name FROM devops_pipeline_scene WHERE repo_key=%s AND is_active=1 ORDER BY name",
    "devops_pipeline_scene_ab0110": "SELECT linked_repos, advanced_options FROM devops_pipeline_scene WHERE scene_id=%s AND repo_key=%s AND is_active=1 LIMIT 1",
    "devops_pipeline_scene_b1eaa2": "SELECT scene_id, nodes_json FROM devops_pipeline_scene WHERE repo_key=%s AND scene_id=%s AND is_active=1",
    "devops_pipeline_scene_7a48a2": "SELECT scene_id, nodes_json, advanced_options FROM devops_pipeline_scene WHERE repo_key=%s AND pr_subscription_enabled=1 AND is_active=1",
    "devops_pipeline_scene_8b6d22": "SELECT nodes_json FROM devops_pipeline_scene WHERE repo_key=%s AND scene_id=%s",
    "devops_pipeline_scene_8c7c25": "SELECT scene_id FROM devops_pipeline_scene WHERE scene_id=%s AND repo_key=%s AND is_active=1 LIMIT 1",
    "grape_accounts_3dd020": "SELECT ga.id FROM grape_accounts ga WHERE ga.id IS NOT NULL AND ga.id NOT IN ('', '0') AND ga.status=1 AND EXISTS (SELECT 1 FROM external_identities ei WHERE ei.grape_user_id=ga.id AND ei.provider=%s AND ei.status=1 AND LOWER(ei.external_login)=LOWER(%s) AND ei.external_login!='') LIMIT 1",
    "grape_accounts_d0ac07": "SELECT id FROM grape_accounts WHERE LOWER(username)=LOWER(%s)",
    "grape_accounts_0b3fdc": "SELECT id FROM grape_accounts WHERE username=%s AND id IS NOT NULL AND id NOT IN ('', '0') LIMIT 1",
    "grape_accounts_e047af": "SELECT id FROM grape_accounts WHERE LOWER(username)=LOWER(%s) LIMIT 1",
    # （`autopilot_tasks_e3fa0b` / `autopilot_subscriptions_13648d` 已下线：调度器改走
    #   `_ANY_QUERIES` 的 `autopilot_task_full_row` / `autopilot_subscribers_by_task`）
    "scene_market_c969bb": "SELECT id, name FROM scene_market WHERE source='official'",
    "scene_market_0d2dd0": "SELECT id FROM scene_market WHERE name=%s AND source='official' LIMIT 1",
    # 用户映射（runtime / insight 代码读）
    "um_feishu_open_ids_all": (
        "SELECT DISTINCT user_id FROM unified_user_mapping WHERE feishu_open_id!='' "
        "AND user_id IS NOT NULL AND user_id NOT IN ('', '0')"),
    "um_feishu_open_id_by_user": (
        "SELECT feishu_open_id FROM unified_user_mapping WHERE user_id=%s AND feishu_open_id!='' LIMIT 1"),
    "um_row_by_feishu_open_id": (
        "SELECT user_id, gitcode_user, feishu_name, gitcode_nickname "
        "FROM unified_user_mapping WHERE feishu_open_id=%s LIMIT 1"),
    # 仓库成员
    "user_ids_by_repo": "SELECT DISTINCT user_id FROM user_repos WHERE repo_key=%s",
    "first_join_user_by_repo": (
        "SELECT user_id FROM user_repos WHERE (repo_key=%s OR repo_key=%s) AND is_join=1 "
        "ORDER BY user_id LIMIT 1"),
    # 巡检任务
    "autopilot_tasks_enabled_brief": (
        "SELECT id, name, engine_runtime_ids FROM autopilot_tasks WHERE enabled=1"),
    # （`autopilot_tasks_enabled_full` / `autopilot_task_last_run` 的 `%s` 版本已下线：
    #   调度器改走 `_ANY_QUERIES` 同名可移植语句，两条拓扑同一份 SQL，不留 MySQL 专用副本）
    "scene_market_official_by_name": (
        "SELECT id, version, content_hash, is_active FROM scene_market "
        "WHERE name=%s AND source='official' LIMIT 1"),
    "scene_market_featured_count": (
        "SELECT COUNT(*) FROM scene_market WHERE source='official' AND is_featured=1 AND is_active=1"),
    "knowledge_ids_scoped": (
        "SELECT id FROM agent_shared_knowledge "
        "WHERE repo_key=%s AND scope=%s AND agent_type=%s AND issue_num=%s"),
}


def read_one(query: str, params: tuple = ()) -> Any | None:
    """按白名单执行单行读；未知查询名抛 KeyError（不静默）。"""
    sql = _READ_QUERIES.get(query)
    if sql is None:
        raise KeyError(f"unknown mgmt read query: {query}")
    with db_registry.cursor("mgmt") as c:
        c.execute(sql, params)
        return c.fetchone()


def read_all(query: str, params: tuple = ()) -> list[Any]:
    """按白名单执行多行读；未知查询名抛 KeyError。"""
    sql = _READ_QUERIES.get(query)
    if sql is None:
        raise KeyError(f"unknown mgmt read query: {query}")
    with db_registry.cursor("mgmt") as c:
        c.execute(sql, params)
        return list(c.fetchall() or [])


# ---------- W2 渠道写原语（runtime IM 进程写 mgmt 归属表；方案 §3.5 M1–M6） ----------
# 统一约束：函数内 SQL 固定、参数化、幂等（UPDATE→INSERT 或 INSERT IGNORE）、
# 目标表均为 mgmt 归属，调用方（runtime/insight）经 lib 或 N13 端点写入。


def release_all_leases(pairs: list[tuple[str, str]]) -> int:
    """批量释放 [(lease_key, token)]，返回实际释放条数（W2）。"""
    released = 0
    for lease_key, token in pairs or []:
        if release_channel_lease(lease_key, token):
            released += 1
    return released


def claim_inbound_dedup(installation_id: str, message_id: str, state: str = "claimed",
                        claim_token: str = "") -> bool:
    """入站消息去重占位（W2）：主键 (installation_id, message_id) 首占返回 True。

    唯一键幂等：并发/重放时第二次返回 False，调用方据此丢弃重复消息。
    """
    with db_registry.cursor("mgmt") as c:
        c.execute("INSERT IGNORE INTO grape_t_channel_inbound_dedup "
                  "(installation_id, message_id, state, claim_token, created_at) "
                  "VALUES (%s, %s, %s, %s, NOW())",
                  (installation_id, message_id, state, claim_token))
        return int(c.rowcount or 0) > 0


def upsert_channel_installation(installation_id: str, channel_type: str, scope: str,
                                owner_user_id: str = "", repo_key: str = "",
                                config: str = "", status: str = "active",
                                legacy_app_id: str = "") -> dict[str, Any]:
    """安装记录幂等 upsert（W2）：先按 id 更新，未命中再按 (legacy_app_id, scope) 更新，
    仍未命中才插入（id 由调用方给定，重放不会产生第二行）。
    """
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE grape_t_channel_installation SET channel_type=%s, scope=%s, "
                  "owner_user_id=%s, repo_key=%s, config=%s, status=%s, legacy_app_id=%s, "
                  "updated_at=NOW() WHERE id=%s",
                  (channel_type, scope, owner_user_id, repo_key, config, status,
                   legacy_app_id, installation_id))
        if int(c.rowcount or 0) > 0:
            return {"action": "updated", "id": installation_id}
        if legacy_app_id:
            c.execute("UPDATE grape_t_channel_installation SET channel_type=%s, scope=%s, "
                      "owner_user_id=%s, repo_key=%s, config=%s, status=%s, updated_at=NOW() "
                      "WHERE legacy_app_id=%s AND scope=%s",
                      (channel_type, scope, owner_user_id, repo_key, config, status,
                       legacy_app_id, scope))
            if int(c.rowcount or 0) > 0:
                return {"action": "updated_by_legacy_app", "id": installation_id}
        try:
            c.execute("INSERT INTO grape_t_channel_installation "
                      "(id, channel_type, scope, owner_user_id, repo_key, config, status, "
                      "legacy_app_id, created_at, updated_at) "
                      "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())",
                      (installation_id, channel_type, scope, owner_user_id, repo_key, config,
                       status, legacy_app_id))
            return {"action": "inserted", "id": installation_id}
        except Exception as exc:  # noqa: BLE001 - 并发插入撞主键：回退为更新
            log.info(f"installation upsert raced ({installation_id}): {exc}")
            c.execute("UPDATE grape_t_channel_installation SET channel_type=%s, scope=%s, "
                      "owner_user_id=%s, repo_key=%s, config=%s, status=%s, updated_at=NOW() "
                      "WHERE id=%s",
                      (channel_type, scope, owner_user_id, repo_key, config, status,
                       installation_id))
            return {"action": "updated_after_conflict", "id": installation_id}


def upsert_chat_session_binding(installation_id: str, channel_chat_id: str,
                                channel_type: str = "", chat_type: str = "", scope: str = "",
                                repo_key: str = "", agent_type: str = "",
                                runtime_session_id: str = "", config: str = "") -> dict[str, Any]:
    """IM 会话绑定 upsert（W2）：(installation_id, channel_chat_id, chat_type) 唯一语义。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE grape_t_channel_chat_session_binding SET channel_type=%s, scope=%s, "
                  "repo_key=%s, agent_type=%s, runtime_session_id=%s, config=%s, "
                  "last_active_at=NOW(), updated_at=NOW() "
                  "WHERE installation_id=%s AND channel_chat_id=%s AND chat_type=%s",
                  (channel_type, scope, repo_key, agent_type, runtime_session_id, config,
                   installation_id, channel_chat_id, chat_type))
        if int(c.rowcount or 0) > 0:
            return {"action": "updated"}
        c.execute("INSERT INTO grape_t_channel_chat_session_binding "
                  "(installation_id, channel_type, channel_chat_id, chat_type, scope, repo_key, "
                  "agent_type, runtime_session_id, config, last_active_at, created_at, updated_at) "
                  "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW(), NOW())",
                  (installation_id, channel_type, channel_chat_id, chat_type, scope, repo_key,
                   agent_type, runtime_session_id, config))
        return {"action": "inserted"}


def upsert_sender_identity(installation_id: str, platform_user_id: str,
                           user_id: str, platform_stable_user_id: str = "") -> dict[str, Any]:
    """发送者身份映射 upsert（W2）：主键 (installation_id, platform_user_id)。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE grape_t_channel_sender_identity SET user_id=%s, "
                  "platform_stable_user_id=%s "
                  "WHERE installation_id=%s AND platform_user_id=%s",
                  (user_id, platform_stable_user_id, installation_id, platform_user_id))
        if int(c.rowcount or 0) > 0:
            return {"action": "updated"}
        c.execute("INSERT INTO grape_t_channel_sender_identity "
                  "(installation_id, platform_user_id, platform_stable_user_id, user_id) "
                  "VALUES (%s, %s, %s, %s)",
                  (installation_id, platform_user_id, platform_stable_user_id, user_id))
        return {"action": "inserted"}


# ---------- W2：事件过滤规则（mgmt 归属；写方 runtime/api 经 lib） ----------

_EVENT_FILTER_WRITABLE = ("event_type", "action", "allow", "actor", "require_changes",
                          "block_changes", "handle_side_effect", "priority", "enabled",
                          "vcs_source")


def add_event_action_filter(fields: dict[str, Any], created_at: str) -> int:
    """新增事件过滤规则（W2），返回新行 id；同 event_type×action 由调用方去重。"""
    cols = [c for c in _EVENT_FILTER_WRITABLE if c in fields]
    cols += ["created_at", "updated_at"]
    vals = [fields[c] for c in cols[:-2]] + [created_at, created_at]
    with db_registry.cursor("mgmt") as c:
        c.execute(f"INSERT INTO event_action_filter ({', '.join(cols)}) "
                  f"VALUES ({', '.join(['%s'] * len(cols))})", tuple(vals))
        return int(getattr(c, "lastrowid", 0) or 0)


def update_event_action_filter(rule_id: int, fields: dict[str, Any], updated_at: str) -> int:
    """按白名单列更新规则（W2）；返回受影响行数（0 = 不存在，供 404）。"""
    unknown = [k for k in fields if k not in _EVENT_FILTER_WRITABLE]
    if unknown:
        raise ValueError(f"column(s) {unknown} not writable through mgmt lib")
    cols = [k for k in fields if k in _EVENT_FILTER_WRITABLE]
    if not cols:
        return 0
    sets = ", ".join(f"{c}=%s" for c in cols) + ", updated_at=%s"
    with db_registry.cursor("mgmt") as c:
        c.execute(f"UPDATE event_action_filter SET {sets} WHERE id=%s",
                  tuple(fields[c] for c in cols) + (updated_at, int(rule_id)))
        return int(c.rowcount or 0)


def delete_event_action_filter(rule_id: int) -> int:
    """删除规则（W2）；返回受影响行数（0 = 不存在）。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("DELETE FROM event_action_filter WHERE id=%s", (int(rule_id),))
        return int(c.rowcount or 0)


# ---------- W3 派生写（outbox 目标域落地；幂等靠唯一键或 action 幂等键） ----------

def add_user_feedback(fields: dict[str, Any], created_at: str) -> int:
    """落一条用户反馈（W3）；返回新行 id。幂等由调用方 action 幂等键保证。"""
    cols = [c for c in ("user_id", "username", "category", "title", "description", "page_url",
                        "repo_key", "user_agent", "attachment_url", "attachment_name",
                        "event_seq", "task_id", "issue_id", "issue_number", "agent_type",
                        "engine_info", "fail_summary", "source", "skill_id", "skill_name",
                        "skill_scope", "issue_url", "feedback_kind") if c in fields]
    cols += ["created_at", "updated_at"]
    vals = [fields[c] for c in cols[:-2]] + [created_at, created_at]
    with db_registry.cursor("mgmt") as c:
        c.execute(f"INSERT INTO user_feedback ({', '.join(cols)}) "
                  f"VALUES ({', '.join(['%s'] * len(cols))})", tuple(vals))
        return int(getattr(c, "lastrowid", 0) or 0)


def save_inbound_message(installation_id: str, message_id: str, chat_id: str = "",
                         sender_id: str = "", text: str = "", created_at: str = "") -> bool:
    """入站消息流水（W3）：主键 (installation_id, message_id) 首写返回 True。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("INSERT IGNORE INTO grape_t_channel_inbound_message "
                  "(installation_id, message_id, chat_id, sender_id, text, created_at) "
                  "VALUES (%s, %s, %s, %s, %s, COALESCE(NULLIF(%s, ''), NOW()))",
                  (installation_id, message_id, chat_id, sender_id, text, created_at or ""))
        return int(c.rowcount or 0) > 0


def upsert_outbound_card(out_track_id: str, installation_id: str = "", channel_type: str = "",
                         channel_chat_id: str = "", chat_type: str = "", payload: str = "",
                         status: str = "pending", last_error: str = "") -> int:
    """外发卡片流水 upsert（W3）：主键 out_track_id，重放只更新状态。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("INSERT INTO grape_t_channel_outbound_card "
                  "(out_track_id, installation_id, channel_type, channel_chat_id, chat_type, "
                  "payload, status, last_error, created_at, updated_at) "
                  "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW()) "
                  "ON DUPLICATE KEY UPDATE status=VALUES(status), last_error=VALUES(last_error), "
                  "payload=IF(VALUES(payload)='', payload, VALUES(payload)), updated_at=NOW()",
                  (out_track_id, installation_id, channel_type, channel_chat_id, chat_type,
                   payload, status, last_error))
        return int(c.rowcount or 0)


# ---------- 用户映射（unified_user_mapping）双拓扑薄封装：kernel/api 进程读写 ----------
# 为什么带 conn 参数：单库/视图期该表就在调用方进程库里（session_manager.db），
# 调用方的 db_lock / 事务语义必须原样保留 → 直接在其连接上执行；
# 三库独立时表只在 mgmt 实例，调用方传 conn=None，本层走 db_registry 的 mgmt 自有 DSN。
# 方言：SQL 一律以 sqlite 方言书写（? 占位 / INSERT OR IGNORE / datetime('now')）——
# MySQLCompatDB 会翻译这三类；conn=None 的原生 pymysql 分支由 _um_sql() 就地翻译。

_UM_NATIVE_SUBS = (("INSERT OR IGNORE", "INSERT IGNORE"),
                   ("datetime('now')", "CAST(NOW() AS CHAR)"))


def _um_sql(sql: str, native: bool) -> str:
    """把以 sqlite 方言书写的**固定** SQL 转成 pymysql 原生方言（值仍走参数）。"""
    if not native:
        return sql
    for src, dst in _UM_NATIVE_SUBS:
        sql = sql.replace(src, dst)
    return sql.replace("?", "%s")


@contextmanager
def _um_cursor(conn: Any = None):
    """产出 (cursor, native_mysql)。给定 conn → 调用方连接（提交/回滚仍归调用方）。"""
    if conn is None:
        with db_registry.cursor("mgmt") as c:
            yield c, True
    else:
        yield conn.cursor(), False


def _um_one(c, native: bool, sql: str, params: tuple = ()):
    c.execute(_um_sql(sql, native), params)
    return c.fetchone()


def resolve_feishu_open_id(login: str, app_id: str = "", conn: Any = None) -> str | None:
    """按平台 login 解析飞书 open_id（回退链与原 session_manager.get_feishu_open_id 一致）。

    FR-20.8：gitcode_user 未命中**或命中但 open_id 空**→ 回退 github_login（GitHub-only 用户）；
    FR-22.5：两者都未命中 → 注册名查 grape_accounts.id → 按 user_id 查 um 行；
    app_id 非空 → 只认该 App 的 open_id（open_id 为 app 级）。
    """
    if not login:
        return None
    with _um_cursor(conn) as (c, native):
        if app_id:
            row = _um_one(c, native,
                          "SELECT feishu_open_id FROM unified_user_mapping "
                          "WHERE gitcode_user=? AND app_id=?", (login, app_id))
            if not row or not row[0]:
                row = _um_one(c, native,
                              "SELECT feishu_open_id FROM unified_user_mapping "
                              "WHERE github_login=? AND app_id=?", (login, app_id))
        else:
            row = _um_one(c, native,
                          "SELECT feishu_open_id FROM unified_user_mapping "
                          "WHERE gitcode_user=?", (login,))
            if not row or not row[0]:
                row = _um_one(c, native,
                              "SELECT feishu_open_id FROM unified_user_mapping "
                              "WHERE github_login=?", (login,))
        if row and row[0]:
            return row[0]
        try:
            ga = _um_one(c, native,
                         "SELECT id FROM grape_accounts WHERE LOWER(username)=LOWER(?) "
                         "AND status=1 LIMIT 1", (login,))
            if ga:
                if app_id:
                    row = _um_one(c, native,
                                  "SELECT feishu_open_id FROM unified_user_mapping "
                                  "WHERE user_id=? AND app_id=?", (ga[0], app_id))
                else:
                    row = _um_one(c, native,
                                  "SELECT feishu_open_id FROM unified_user_mapping "
                                  "WHERE user_id=?", (ga[0],))
                return row[0] if row else None
        except Exception as exc:  # noqa: BLE001 - grape_accounts 可能不存在（原实现同样吞掉）
            log.debug(f"resolve_feishu_open_id: grape_accounts fallback skipped: {exc}")
        return None


def list_user_mappings(conn: Any = None) -> list[tuple]:
    """全部已知映射 (gitcode_user, github_login, feishu_open_id, feishu_name, gitcode_nickname)。

    只取 gitcode_user / github_login 至少一个非空的行（原 get_feishu_mapping 的 where 口径）。
    """
    with _um_cursor(conn) as (c, native):
        c.execute(_um_sql(
            "SELECT gitcode_user, github_login, feishu_open_id, feishu_name, gitcode_nickname "
            "FROM unified_user_mapping WHERE gitcode_user!='' OR github_login!=''", native))
        return [tuple(r) for r in (c.fetchall() or [])]


def list_feishu_name_open_id_pairs(conn: Any = None) -> list[tuple]:
    """群成员 (feishu_name, feishu_open_id)：仅 feishu_name 非空行。"""
    with _um_cursor(conn) as (c, native):
        c.execute(_um_sql(
            "SELECT feishu_name, feishu_open_id FROM unified_user_mapping "
            "WHERE feishu_name!=''", native))
        return [tuple(r) for r in (c.fetchall() or [])]


def bind_feishu_mapping_row(user_id: Any, open_id: str, feishu_name: str, app_id: str,
                            updated_at: str, conn: Any = None) -> dict[str, Any]:
    """FR-18.7 注册名语境绑定飞书：建行（INSERT OR IGNORE）+ 只写飞书三列。

    **不提交**：单库拓扑下提交/回滚归调用方（原 session_manager.bind_feishu_identity
    在同一 db_lock 内两条语句后 commit）；conn=None 时走 mgmt 自有连接（autocommit）。
    """
    with _um_cursor(conn) as (c, native):
        c.execute(_um_sql("INSERT OR IGNORE INTO unified_user_mapping (user_id) VALUES (?)", native),
                  (user_id,))
        created = int(c.rowcount or 0)
        c.execute(_um_sql(
            "UPDATE unified_user_mapping SET feishu_open_id=?, feishu_name=?, app_id=?, "
            "updated_at=? WHERE user_id=?", native),
            (open_id, feishu_name, app_id, updated_at, user_id))
        return {"created": created, "changed": int(c.rowcount or 0)}


def sync_user_mapping(gitcode_user: str, open_id: str = "", feishu_name: str = "",
                      gitcode_nickname: str = "", app_id: str = "", user_id: Any = 0,
                      updated_at: str = "", conn: Any = None) -> dict[str, Any]:
    """按判定规则写 unified_user_mapping 整行（与原 update_unified_user_info 逐句等价）。

    判定（feishu-app-scoped-openid-fix.md §2.2，\"清空\"由 app_id 变化触发，而非 open_id 为空）：
      - app_id 非空 且 != 存储 app_id → 刷新 app_id，清空 open_id/feishu_name（换 app 需重确认）；
      - open_id 非空 → 写 open_id + feishu_name（有则写）+ app_id（有则写）；
      - 否则（open_id 空且 app 未变，如 OAuth 登录）→ 仅刷 nickname/updated_at，保留 open_id/app_id。
    写入：有真实 user_id → INSERT OR IGNORE 建行 + CASE 守卫更新（gitcode_user 空串不覆盖真值）；
    无 user_id 但有既有行 → 按既有 user_id 更新（不动 gitcode_user）；两者皆无 → skipped。
    返回 {"action": "updated"|"skipped", "user_id": ..., "created": n, "changed": n}。**不提交**。
    """
    with _um_cursor(conn) as (c, native):
        stored = _um_one(c, native,
                         "SELECT user_id, feishu_open_id, feishu_name, app_id "
                         "FROM unified_user_mapping WHERE gitcode_user=?", (gitcode_user,))
        stored_open = (stored[1] or "") if stored else ""
        stored_name = (stored[2] or "") if stored else ""
        stored_app = (stored[3] or "") if stored else ""
        app_changed = bool(app_id) and app_id != stored_app
        if open_id:
            final_app = app_id or stored_app
        elif app_changed:
            open_id = ""
            feishu_name = ""
            final_app = app_id
        else:
            open_id = stored_open
            if not feishu_name:
                feishu_name = stored_name
            final_app = stored_app
        created = 0
        if user_id:
            c.execute(_um_sql(
                "INSERT OR IGNORE INTO unified_user_mapping (user_id, updated_at) "
                "VALUES (?, datetime('now'))", native), (user_id,))
            created = int(c.rowcount or 0)
            c.execute(_um_sql(
                "UPDATE unified_user_mapping SET gitcode_user=CASE WHEN ?='' THEN gitcode_user "
                "ELSE ? END, gitcode_nickname=?, feishu_open_id=?, feishu_name=?, app_id=?, "
                "updated_at=? WHERE user_id=?", native),
                (gitcode_user, gitcode_user, gitcode_nickname, open_id, feishu_name,
                 final_app, updated_at, user_id))
        elif stored:
            c.execute(_um_sql(
                "UPDATE unified_user_mapping SET gitcode_nickname=?, feishu_open_id=?, "
                "feishu_name=?, app_id=?, updated_at=? WHERE user_id=?", native),
                (gitcode_nickname, open_id, feishu_name, final_app, updated_at, stored[0]))
        else:
            # 无 user_id 也无既有记录：跳过（user_id 必须为真实 grape_accounts.id）
            return {"action": "skipped", "user_id": 0, "created": 0, "changed": 0}
        return {"action": "updated", "user_id": user_id or stored[0], "created": created,
                "changed": int(c.rowcount or 0)}


# ---------- unified_user_mapping 本地库引导（DDL + 兼容列迁移 + 回填） ----------
# 表归 mgmt 域，schema 引导语句随之归位；kernel/api 进程在**单库/视图期**启动时仍需
# 保证本库有该表，故按「传入调用方连接」的方式复用同一份 DDL（不接受拼接 SQL）。
UNIFIED_USER_MAPPING_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS unified_user_mapping (
    user_id INTEGER PRIMARY KEY,
    gitcode_user TEXT DEFAULT '',
    gitcode_nickname TEXT DEFAULT '',
    feishu_open_id TEXT DEFAULT '',
    feishu_name TEXT DEFAULT '',
    app_id TEXT DEFAULT '',               -- ★ 产生 feishu_open_id 的飞书 App（open_id 为 app 级，见 feishu-app-scoped-openid-fix.md）
    github_login TEXT DEFAULT '',
    dingtalk_user_id TEXT DEFAULT '',
    updated_at TEXT DEFAULT (datetime('now'))
)
"""



def unified_user_mapping_ddl() -> str:
    """unified_user_mapping 建表 DDL（kernel 初始化与单测复用；常量本身不对外暴露）。"""
    return UNIFIED_USER_MAPPING_TABLE_SQL

def ensure_user_mapping_schema(conn: Any) -> None:
    """在调用方连接上引导 unified_user_mapping（与原 session_manager 启动块逐步骤等价）。

    步骤与容错口径（每步独立 try/except，仅 CREATE 允许抛出——原实现同样在启动时直接抛）：
      1) 结构不匹配（缺 gitcode_nickname/github_login/dingtalk_user_id）→ DROP 后重建；
      2) CREATE TABLE IF NOT EXISTS（UNIFIED_USER_MAPPING_TABLE_SQL）；
      3) 兼容列 gitcode_id（Issue #211）；
      4) 回填：grape_accounts 已有账号建空行 + external_identities 回填平台列真值（只填空值）；
      5) 兼容列 app_id（feishu-app-scoped-openid-fix.md）。
    幂等：可每次启动执行。conn 必填（DDL 必须落在调用方所在库，不能走跨域连接）。
    """
    if conn is None:
        raise ValueError("ensure_user_mapping_schema 需要调用方连接（本地库引导）")
    # 1) 彻底重建：结构不匹配新 DDL 则 DROP 后重建（历史遗留表为空，直接 DROP 无数据丢失）
    try:
        _um_cols = [r[1] for r in conn.execute("PRAGMA table_info(unified_user_mapping)").fetchall()]
        if _um_cols and not {"gitcode_nickname", "github_login", "dingtalk_user_id"}.issubset(set(_um_cols)):
            conn.execute("DROP TABLE unified_user_mapping")
            conn.commit()
            log.info("Rebuilt unified_user_mapping (structure mismatch -> dropped & recreated)")
    except Exception as e:  # noqa: BLE001
        log.warning(f"Rebuild unified_user_mapping check failed: {e}")
    # 2) 建表（失败必须抛出：原实现在启动时同样直接抛）
    conn.execute(UNIFIED_USER_MAPPING_TABLE_SQL)
    # 3) 兼容列 gitcode_id（Issue #211，非 OAuth 注册用户的关联字段）
    try:
        _um_cols_gid = [r[1] for r in conn.execute("PRAGMA table_info(unified_user_mapping)").fetchall()]
        if "gitcode_id" not in _um_cols_gid:
            conn.execute("ALTER TABLE unified_user_mapping ADD COLUMN gitcode_id TEXT DEFAULT ''")
            conn.commit()
            log.info("Added unified_user_mapping.gitcode_id column")
    except Exception as e:  # noqa: BLE001
        log.warning(f"Add unified_user_mapping.gitcode_id failed: {e}")
    # 4) 回填：grape_accounts 已有但未映射的用户（INSERT OR IGNORE 不覆盖已有飞书绑定），
    #    使 /api/tasks/notify 能解析 assignee→user_id；幂等，每次启动执行
    try:
        try:
            _has_ga = conn.execute("SELECT 1 FROM grape_accounts LIMIT 1").fetchone()
        except Exception:
            _has_ga = None  # 表不存在
        if _has_ga:
            # FR-18.4: backfill 只建 (user_id) 空行，不灌注册名
            conn.execute(
                "INSERT OR IGNORE INTO unified_user_mapping (user_id) "
                "SELECT id FROM grape_accounts WHERE id IS NOT NULL AND id NOT IN ('', '0')")
            # FR-18.4: 从 external_identities 回填平台列真值（仅填空值不覆盖 PAT 已写真值）
            try:
                conn.execute(
                    "UPDATE unified_user_mapping SET gitcode_user="
                    "(SELECT ei.external_login FROM external_identities ei "
                    "WHERE ei.grape_user_id=unified_user_mapping.user_id "
                    "AND ei.provider='gitcode' AND ei.status=1 AND ei.external_login!='' LIMIT 1) "
                    "WHERE (gitcode_user IS NULL OR gitcode_user='')")
                conn.execute(
                    "UPDATE unified_user_mapping SET github_login="
                    "(SELECT ei.external_login FROM external_identities ei "
                    "WHERE ei.grape_user_id=unified_user_mapping.user_id "
                    "AND ei.provider='github' AND ei.status=1 AND ei.external_login!='' LIMIT 1) "
                    "WHERE (github_login IS NULL OR github_login='')")
            except Exception as exc:  # noqa: BLE001 - 列不存在时跳过，但不再静默
                log.warning(f"backfill github_login failed: {exc}")
            # 补充 gitcode_id 关联：从 external_identities 读
            try:
                conn.execute(
                    "UPDATE unified_user_mapping SET gitcode_id = "
                    "(SELECT ei.external_id FROM external_identities ei "
                    "WHERE ei.grape_user_id = unified_user_mapping.user_id AND ei.provider='gitcode') "
                    "WHERE gitcode_id='' AND user_id IN "
                    "(SELECT grape_user_id FROM external_identities WHERE provider='gitcode')")
            except Exception as exc:  # noqa: BLE001 - external_identities 表可能不存在
                log.warning(f"backfill gitcode_id failed: {exc}")
            conn.commit()
        else:
            log.info("grape_accounts table not yet created, skipping backfill")
    except Exception as e:  # noqa: BLE001
        log.warning(f"Backfill unified_user_mapping failed: {e}")
    # 5) 兼容列 app_id（feishu-app-scoped-openid-fix.md，open_id 为 app 级）
    try:
        _um_cols2 = [r[1] for r in conn.execute("PRAGMA table_info(unified_user_mapping)").fetchall()]
        if "app_id" not in _um_cols2:
            conn.execute("ALTER TABLE unified_user_mapping ADD COLUMN app_id TEXT DEFAULT ''")
            conn.commit()
            log.info("Added unified_user_mapping.app_id column")
    except Exception as e:  # noqa: BLE001
        log.warning(f"Add unified_user_mapping.app_id failed: {e}")

# ── 渠道安装表（grape_t_channel_installation 归 mgmt）────────────────────────
# runtime/im 需要读写这张表；SQL 文本只放在本模块一份，调用方传自己的连接进来
# （连接仍归调用方管事务/关闭，语义零变化）。

def installation_active_row(conn, scope: str, key: str, channel_type: str = "") -> tuple | None:
    """按轨 + 归属 key 取最新一条活跃安装。"""
    sql = ("SELECT id, channel_type, scope, owner_user_id, repo_key, config "
           "FROM grape_t_channel_installation WHERE status='active' AND scope=? "
           "AND COALESCE(NULLIF(repo_key,''), owner_user_id)=COALESCE(?,?)")
    params: list = [scope, key, key]
    if channel_type:
        sql += " AND channel_type=?"
        params.append(channel_type)
    return conn.execute(sql + " ORDER BY updated_at DESC LIMIT 1", tuple(params)).fetchone()


def installation_config_by_app(conn, app_id: str, scope: str, key: str) -> str | None:
    """按 legacy_app_id 取该轨安装的 config 原文。"""
    row = conn.execute(
        "SELECT config FROM grape_t_channel_installation WHERE legacy_app_id=? AND scope=? "
        "AND COALESCE(NULLIF(repo_key,''), owner_user_id)=COALESCE(?,?)",
        (app_id, scope, key, key)).fetchone()
    return row[0] if row else None


def installation_activate(conn, app_id: str, scope: str, key: str) -> None:
    """把该 app 的安装行置 active（换 app 复用同一行）。"""
    conn.execute(
        "UPDATE grape_t_channel_installation SET status='active', updated_at=datetime('now') "
        "WHERE legacy_app_id=? AND scope=? "
        "AND COALESCE(NULLIF(repo_key,''), owner_user_id)=COALESCE(?,?)",
        (app_id, scope, key, key))


def installation_revoke(conn, channel_type: str, scope: str, app_id: str, key: str) -> int:
    """解绑：置 revoked（不硬删），返回受影响行数。"""
    cur = conn.execute(
        "UPDATE grape_t_channel_installation SET status='revoked', updated_at=datetime('now') "
        "WHERE status<>'revoked' AND channel_type=? AND scope=? AND legacy_app_id=? "
        "AND COALESCE(NULLIF(repo_key,''), owner_user_id)=COALESCE(?,?)",
        (channel_type, scope, app_id, key, key))
    return int(getattr(cur, "rowcount", 0) or 0)


# ===== 89 轮 F1：安装表拓扑自适应原语（runtime 侧读写统一入口，SQL 只在本域留一份）=====
# 供 src/domains/runtime/im/engine_wiring 的读/写调用：替代其自写
# `uses_own_dsn ? db_pair : _connect` 回落（第三处拓扑判定，违反 kernel
# 唯一路由原则）。写路径经 cross_write（W2「lib 同步写」通道，见
# docs/weekly-11/cross-domain-write-channel.csv:17）提交幂等意图后落到本族。


def installation_active_row_any(scope: str, key: str, channel_type: str = "") -> tuple | None:
    """按轨 + 归属 key 取最新活跃安装行（六列），拓扑自适应。"""
    with _any_cursor() as c:
        return installation_active_row(c, scope, key, channel_type)


def installation_config_by_app_any(app_id: str, scope: str, key: str) -> str | None:
    """按 legacy_app_id 取该轨安装的 config 原文，拓扑自适应。"""
    with _any_cursor() as c:
        return installation_config_by_app(c, app_id, scope, key)


def installation_upsert_any(channel_type: str, scope: str, owner_user_id: str,
                            repo_key: str, config: dict, app_id: str) -> None:
    """幂等 upsert 安装行（复用 migrations_001 公开入口），拓扑自适应写。"""
    from src.kernel.migration_loader import load_migration_module
    _m = load_migration_module("001_channel_tables")
    class _CurAsConn:
        """sqlite 游标适配成 conn 形态（migrations_001 的 upsert 用 conn.cursor()）。"""

        def __init__(self, cur):
            self._cur = cur

        def cursor(self):
            return self._cur

        def execute(self, sql, params=None):
            return self._cur.execute(sql) if params is None else self._cur.execute(
                sql, tuple(params))

    with _any_cursor(write=True) as c:
        _m.upsert_installation(_CurAsConn(c), channel_type, scope, owner_user_id,
                               repo_key, config, app_id)


def installation_activate_any(app_id: str, scope: str, key: str) -> None:
    """把该 app 的安装行置 active，拓扑自适应写。"""
    with _any_cursor(write=True) as c:
        installation_activate(c, app_id, scope, key)


def installation_non_revoked_row_any(scope: str, key: str, channel_type: str = "") -> tuple | None:
    """按轨 + 归属 key 取最新一条**未撤销**行（95 轮 R1：含 disabled——
    解绑补偿定位不得只看 active，否则 disabled 渠道的 revoke 重放静默 0 行
    被记成 applied）。"""
    sql = ("SELECT id, channel_type, scope, owner_user_id, repo_key, config "
           "FROM grape_t_channel_installation WHERE status<>'revoked' AND scope=? "
           "AND COALESCE(NULLIF(repo_key,''), owner_user_id)=COALESCE(?,?)")
    params: list = [scope, key, key]
    if channel_type:
        sql += " AND channel_type=?"
        params.append(channel_type)
    with _any_cursor() as c:
        return c.execute(sql + " ORDER BY updated_at DESC LIMIT 1", tuple(params)).fetchone()


def installation_revoke_any(channel_type: str, scope: str, app_id: str, key: str) -> int:
    """解绑：置 revoked（不硬删），返回受影响行数，拓扑自适应写。"""
    with _any_cursor(write=True) as c:
        return installation_revoke(c, channel_type, scope, app_id, key)


def installation_active_configs(conn) -> list[tuple]:
    """所有活跃安装的 (id, config)，供运行时状态就地更新。"""
    return conn.execute(
        "SELECT id, config FROM grape_t_channel_installation WHERE status='active'").fetchall()


def installation_set_config(conn, cfg_json: str, row_id) -> None:
    """就地写回某行 config。"""
    conn.execute("UPDATE grape_t_channel_installation SET config=? WHERE id=?", (cfg_json, row_id))


def installation_active_installs(conn) -> list[tuple]:
    """所有活跃安装的完整六列（按 config.app_id 反查安装用）。"""
    return conn.execute(
        "SELECT id, scope, owner_user_id, repo_key, config, status "
        "FROM grape_t_channel_installation WHERE status='active'").fetchall()



# ---------- 任意拓扑原语（自有 DSN 走 db_registry；单库/测试拓扑回落进程主库）----------
#
# runtime / insight 进程要读写在 mgmt 库的表（渠道租约、动作过滤器）时，SQL 只在本域留一份，
# 连接按拓扑自适应：有自有 DSN → mgmt 连接；没有（单库 / 视图期 / 测试）→ 进程主库 + db_lock。
# 方言一律可移植（`?` 占位符 / `datetime('now')` / `IFNULL`），两条连接都能执行。


@contextmanager
def _any_cursor(write: bool = False):
    """mgmt 表游标：自有 DSN 优先（autocommit），否则回落进程主库（持有 db_lock）。"""
    if db_registry.uses_own_dsn("mgmt"):
        with db_registry.cursor("mgmt") as c:
            yield c
        return
    from src.kernel.session_manager import db as _pdb, db_lock as _plock

    with _plock:
        c = _pdb.cursor()
        yield c
        if write:
            _pdb.commit()


@contextmanager
def _owner_cursor(cursor: Any = None):
    """能效看板取数游标：单库/测试拓扑复用调用方游标，自有 DSN 时忽略它。

    能效看板模块（insight/observability/efficiency）的设计契约是「喂一个 cursor +
    SQLite 建表即可单测」。单库拓扑下调用方游标与进程主库本就是同一个库，复用它省
    一次嵌套加锁并保住调用方的事务快照；三库拓扑（本域有自有 DSN）下调用方游标指向
    insight 进程库（没有本域表），必须忽略 —— 那正是原来 1146 的来源。
    """
    if cursor is not None and not db_registry.uses_own_dsn("mgmt"):
        yield cursor
        return
    with _any_cursor() as c:
        yield c


@contextmanager
def _owner_write_cursor(cursor: Any = None):
    """写原语的取游标口径（配套 `_owner_cursor` 的读侧）。

    - 单库 / 测试拓扑 + 调用方传了游标 → 复用调用方游标，**提交责任留在调用方**
      （调用点原本就在自己连接上 `commit()`，语义逐字不变）；
    - 自有 DSN 拓扑 → 忽略调用方游标，走 `db_registry.cursor("mgmt")`（共享连接
      autocommit，语句即提交）—— 忽略那一跳正是 1146 的修复；
    - 单库拓扑但调用方没传游标 → 走 `_any_cursor(write=True)` 由本域提交。
      少了这一支，`cursor=None` 的调用方会**静默丢写**（进程库游标不提交）。
    """
    if cursor is not None and not db_registry.uses_own_dsn("mgmt"):
        yield cursor
        return
    with _any_cursor(write=True) as c:
        yield c


@contextmanager
def _same_domain_write_cursor(cursor: Any = None):
    """写游标：**调用方与表同库**时复用其游标，真跨域才换本域连接。

    `_owner_write_cursor` 只在「本域没有自有 DSN」时复用调用方游标；但在 **mgmt 进程内**
    （`current_domain()=="mgmt"` + 自有 DSN）调用方的进程库就是本域库——`mgmt_lib(
    foreign_only=True)` 正是为此返回 None，把同域写留在调用方本地事务里。若照
    `_owner_write_cursor` 一味忽略游标，写会落到 autocommit 的独立连接，调用方随后的
    `rollback()` 就管不到它（事务边界被悄悄改掉）。故这里多一条「同域」判据：
      - 单库 / 视图期 / 测试（无自有 DSN）→ 复用调用方游标；
      - mgmt 进程内（同域）→ 复用调用方游标；
      - 其它域的进程 + 自有 DSN → 忽略调用方游标（那是外域库句柄，写不到本域表），
        走 `_any_cursor(write=True)` 由本域提交。
    提交责任在复用分支里仍留在调用方（与原 SQL 语义逐字一致）。
    """
    if cursor is not None and (not db_registry.uses_own_dsn("mgmt")
                               or db_registry.current_domain() == "mgmt"):
        yield cursor
        return
    with _any_cursor(write=True) as c:
        yield c


@contextmanager
def _same_domain_read_cursor(cursor: Any = None):
    """读游标：**调用方与表同库**时复用它，真跨域才换本域连接（读侧配套 `_same_domain_write_cursor`）。

    `_owner_cursor` 只在「本域没有自有 DSN」时复用调用方游标；mgmt 进程内（同域 + 自有
    DSN）它会另开 mgmt 连接，读的是另一条事务快照 —— 调用方在同一事务里刚改过的行就看不见。
    读侧不涉及提交责任，但快照口径同样是原 SQL 语义的一部分，故这里与写侧共用同一条判据：
      - 单库 / 视图期 / 测试（无自有 DSN）→ 复用调用方游标（同一事务快照）；
      - mgmt 进程内（同域）→ 复用调用方游标；
      - 其它域的进程 + 自有 DSN → 忽略调用方游标（那是外域库句柄，看不到本域表）。
    """
    if cursor is not None and (not db_registry.uses_own_dsn("mgmt")
                               or db_registry.current_domain() == "mgmt"):
        yield cursor
        return
    with _any_cursor() as c:
        yield c


@contextmanager
def _any_tx():
    """多语句组合写：自有 DSN → 独立非 autocommit 连接（真事务）；单库 → 进程库 + db_lock。"""
    if db_registry.uses_own_dsn("mgmt"):
        with db_registry.transaction("mgmt") as c:
            yield c
        return
    from src.kernel.session_manager import db as _pdb, db_lock as _plock

    with _plock:
        c = _pdb.cursor()
        try:
            yield c
            _pdb.commit()
        except Exception:
            try:
                _pdb.rollback()
            except Exception as exc:  # noqa: BLE001 - 回滚失败不掩盖原异常
                log.debug(f"mgmt public rollback skipped: {exc}")
            raise


# ---------- 任意拓扑具名查询（`?` 占位符：SQL 只在 owner 域留一份） ----------
#
# 与 `_READ_QUERIES` 的区别：那是只在「自有 DSN」拓扑可用的 MySQL 方言（`%s`），
# 调用方必须自带本地兜底 SQL —— 兜底 SQL 正是跨域表引用的来源。这里一律可移植
# 方言（`?`），自有 DSN → mgmt 连接；单库 / 视图期 / 测试 → 进程主库，同一份 SQL
# 两条连接都能执行，调用方不需要（也不允许）再留兜底 SQL。

# Official-feedback routing SQL fragments, derived from the same constants as
# feedback_routes_to_official() (Issue #7025).
_official_scope_clause = " OR ".join(
    f"LOWER(COALESCE(skill_scope,''))='{_s}'" for _s in _OFFICIAL_FEEDBACK_SCOPES)
_official_kind_list = ",".join(f"'{_k}'" for _k in _OFFICIAL_FEEDBACK_KINDS)

_ANY_QUERIES: dict[str, str] = {
    # D109 平台对象模型（四表归 mgmt 域）：runtime 读平台卡、写 bot 巡检状态都走本域
    # 原语，不再各自用 ORM 直连自己的库（拆库后那是另一份空/陈旧副本）。
    # 凭据列（bot_token_enc / client_*_enc）一律不出域。
    "repo_platform_cards": (
        "SELECT provider, name, dialect, host, scheme, pr_web_path, api_base, api_auth, webhook_path, event_header, "
        "webhook_verify, webhook_dialect, pr_head_filter, clone_auth, issue_write_form, "
        "branch_create_form, create_repo_options, issue_search, git_tree_family, "
        "pr_comment_endpoint, "
        "pr_labels_via_issues, workflows_write, legacy_token_symbol, pat_create_url, "
        "token_storage_field, webhook_token_field, bot_username, bot_token_status, "
        "bot_checked_at, owner_fallback, download_base, user_images_base, brand_color, ca_bundle, "
        "webhook_action_map, webhook_body_paths, webhook_content_key_paths, "
        "webhook_redact_keys, webhook_object_family_paths "
        "FROM grape_t_repo_platforms WHERE enabled=1 ORDER BY provider"),
    "repo_platform_cards_all": (
        "SELECT provider, name, dialect, host, scheme, pr_web_path, api_base, api_auth, webhook_path, event_header, "
        "webhook_verify, webhook_dialect, pr_head_filter, clone_auth, issue_write_form, "
        "branch_create_form, create_repo_options, issue_search, git_tree_family, "
        "pr_comment_endpoint, "
        "pr_labels_via_issues, workflows_write, legacy_token_symbol, pat_create_url, "
        "token_storage_field, webhook_token_field, bot_username, bot_token_status, "
        "bot_checked_at, owner_fallback, download_base, user_images_base, brand_color, ca_bundle, "
        "webhook_action_map, webhook_body_paths, webhook_content_key_paths, "
        "webhook_redact_keys, webhook_object_family_paths "
        "FROM grape_t_repo_platforms ORDER BY provider"),
    "repo_platform_bot_status_set": (
        "UPDATE grape_t_repo_platforms SET bot_token_status=?, bot_checked_at=?, updated_at=? "
        "WHERE provider=?"),
    # 平台身份（external_identities 归本域）：按平台 login 取账号 id（FR-21.2）。
    # 原调用方 runtime/im/feishu_async 是「mgmt_lib 优先 + 进程库兜底 SQL」双分支，
    # 兜底那句只在 lib 不可用时执行（单库/视图期），却正是跨域表引用的来源；且三库
    # 拓扑下 lib 不可用时 runtime 库根本没有 external_identities（视图 0 → 1146），
    # 群成员映射会静默失配。上移后两条拓扑跑同一句，调用方不再留 SQL。
    "external_user_id_by_external_login": (
        "SELECT ei.grape_user_id FROM external_identities ei "
        "WHERE ei.provider=? AND ei.external_login=? AND ei.status=1 LIMIT 1"),
    # 用户映射：按平台列取映射用户（列名由本域白名单挑选，调用方不得拼列名）
    "um_user_id_by_gitcode_user": (
        "SELECT user_id FROM unified_user_mapping "
        "WHERE gitcode_user=? AND gitcode_user!='' AND user_id!='' AND user_id!='0' LIMIT 1"),
    "um_user_id_by_github_login": (
        "SELECT user_id FROM unified_user_mapping "
        "WHERE github_login=? AND github_login!='' AND user_id!='' AND user_id!='0' LIMIT 1"),
    # 用户映射：优先「登录账号存在且启用」的那条映射（issues_center 原语句的 EXISTS 子句）。
    # 单列 um.user_id、谓词与 ORDER BY um.user_id LIMIT 1 逐字照抄；列名仍由本域白名单挑选。
    "um_account_user_id_by_gitcode_user": (
        "SELECT um.user_id FROM unified_user_mapping um "
        "WHERE um.gitcode_user=? "
        "AND (um.user_id IS NOT NULL AND um.user_id != '' AND um.user_id != '0') "
        "AND EXISTS (SELECT 1 FROM grape_accounts ga WHERE ga.id=um.user_id AND ga.status=1) "
        "ORDER BY um.user_id LIMIT 1"),
    "um_account_user_id_by_github_login": (
        "SELECT um.user_id FROM unified_user_mapping um "
        "WHERE um.github_login=? "
        "AND (um.user_id IS NOT NULL AND um.user_id != '' AND um.user_id != '0') "
        "AND EXISTS (SELECT 1 FROM grape_accounts ga WHERE ga.id=um.user_id AND ga.status=1) "
        "ORDER BY um.user_id LIMIT 1"),
    # 用户 → 平台登录名（gitcode 优先、空则 github；COALESCE/NULLIF 照抄原语句）
    "um_platform_login_by_user": (
        "SELECT COALESCE(NULLIF(gitcode_user,''), NULLIF(github_login,'')) "
        "FROM unified_user_mapping WHERE user_id=? AND user_id!='' AND user_id!='0' LIMIT 1"),
    # ── 飞书通道列（channel_directory 原「mgmt_lib 优先 + 本地兜底 SQL」的兜底侧上移）──
    # 兜底 SQL 只在单库/视图期执行，却正是跨域表引用的来源；上移到 owner 域后
    # 自有 DSN 与单库拓扑跑同一份语句，调用方不再保留任何 um SQL。
    "um_insert_ignore_user": "INSERT OR IGNORE INTO unified_user_mapping (user_id) VALUES (?)",
    "um_set_feishu_by_user": (
        "UPDATE unified_user_mapping SET feishu_open_id=?, feishu_name=?, app_id=?, "
        "updated_at=datetime('now') WHERE user_id=? "
        "AND (user_id IS NOT NULL AND user_id != '' AND user_id != '0')"),
    "um_feishu_open_id_by_user": (
        "SELECT feishu_open_id FROM unified_user_mapping "
        "WHERE user_id=? AND feishu_open_id!='' LIMIT 1"),
    "um_row_by_feishu_open_id": (
        "SELECT user_id, gitcode_user, feishu_name, gitcode_nickname "
        "FROM unified_user_mapping WHERE feishu_open_id=? LIMIT 1"),
    "um_clear_feishu_by_app": (
        "UPDATE unified_user_mapping SET feishu_open_id='', feishu_name='', app_id='', "
        "updated_at=? WHERE app_id=?"),
    "um_clear_feishu_by_user": (
        "UPDATE unified_user_mapping SET feishu_open_id='', feishu_name='', app_id='', "
        "updated_at=? WHERE user_id=?"),
    "um_set_nickname_by_user": (
        "UPDATE unified_user_mapping SET gitcode_nickname=?, updated_at=datetime('now') "
        "WHERE user_id=?"),
    # um 名字域兜底（FR-CQ-1）：平台列 → 该列上的 open_id，列名只在本域白名单挑
    # um 名字域兜底（FR-17.1）：平台列 → 该列上的飞书昵称，列名只在本域白名单挑。
    # 原调用点（runtime pipeline 责任人展示）用 f-string 拼列名；空列名拼出的
    # `WHERE =?` 语法错被吞成「回退平台用户名」，故此处未登记列返回空串，由调用方回退。
    "um_feishu_name_by_gitcode_user": (
        "SELECT feishu_name FROM unified_user_mapping "
        "WHERE gitcode_user=? AND feishu_name!='' LIMIT 1"),
    "um_feishu_name_by_github_login": (
        "SELECT feishu_name FROM unified_user_mapping "
        "WHERE github_login=? AND feishu_name!='' LIMIT 1"),
    "um_feishu_open_id_by_gitcode_user": (
        "SELECT feishu_open_id FROM unified_user_mapping "
        "WHERE gitcode_user=? AND feishu_open_id!='' LIMIT 1"),
    "um_feishu_open_id_by_github_login": (
        "SELECT feishu_open_id FROM unified_user_mapping "
        "WHERE github_login=? AND feishu_open_id!='' LIMIT 1"),
    # 平台 login → 账号 id（账号名≠平台 login 时以 external_identities 为准）
    "account_id_by_platform_login": (
        "SELECT ga.id FROM grape_accounts ga "
        "WHERE ga.id IS NOT NULL AND ga.id NOT IN ('', '0') AND ga.status=1 "
        "AND EXISTS (SELECT 1 FROM external_identities ei "
        "WHERE ei.grape_user_id=ga.id AND ei.provider=? AND ei.status=1 "
        "AND LOWER(ei.external_login)=LOWER(?) AND ei.external_login!='') LIMIT 1"),
    # 仓库成员：平台 login → user_id（三级回退的最后一级，未注册用户靠它命中）
    "repo_user_id_by_platform_login": (
        "SELECT ur.user_id FROM user_repos ur "
        "JOIN grape_accounts ga ON ga.id = ur.user_id "
        "WHERE ga.status=1 "
        "AND EXISTS (SELECT 1 FROM external_identities ei "
        "WHERE ei.grape_user_id=ga.id AND ei.provider=? AND ei.status=1 "
        "AND LOWER(ei.external_login)=LOWER(?) AND ei.external_login!='') "
        "AND (ur.repo_key=? OR ur.repo_key=?) AND ur.is_join=1 LIMIT 1"),
    "first_join_user_id_by_repo": (
        "SELECT user_id FROM user_repos WHERE (repo_key=? OR repo_key=?) AND is_join=1 "
        "ORDER BY user_id LIMIT 1"),
    "user_repo_keys_by_username": (
        "SELECT ur.repo_key FROM user_repos ur JOIN grape_accounts ua ON ua.id = ur.user_id "
        "WHERE LOWER(ua.username)=LOWER(?) AND ur.is_join = 1"),
    # 场景 / 自动化任务（管理域表；runtime 的引擎绑定维护读）
    "active_scene_nodes": "SELECT id, nodes_json FROM devops_pipeline_scene WHERE is_active=1",
    # 场景节点按行号覆写（runtime 引擎绑定维护的写：recovery / engine_select）。
    # 原实现是调用方本地游标上的兜底句，三库拓扑下进程库没有本表（视图 0 → 1146）；
    # 上移后两条拓扑同一份语句，参数序 `(nodes_json, updated_at 值, id)` 与原句逐字一致
    # ——注意 `updated_at` 是**调用方算好的值**，不是 NOW()。
    "scene_nodes_write_by_id": (
        "UPDATE devops_pipeline_scene SET nodes_json=?, updated_at=? WHERE id=?"),
    "active_scene_bindings": (
        "SELECT id, repo_key, scene_id, nodes_json FROM devops_pipeline_scene WHERE is_active=1"),
    "enabled_autopilot_engine_ids": (
        "SELECT id, name, engine_runtime_ids FROM autopilot_tasks WHERE enabled=1"),
    "autopilot_engine_ids_nonempty": (
        "SELECT id, engine_runtime_ids FROM autopilot_tasks WHERE engine_runtime_ids != ''"),
    "autopilot_engine_ids_set": "UPDATE autopilot_tasks SET engine_runtime_ids=? WHERE id=?",
    # ── 知识关联读（scene_knowledge_ref × agent_shared_knowledge，两张都属 mgmt）──
    # 同域 JOIN 只能留在 owner 侧：调用方原先在 kernel 里 JOIN 两张 mgmt 表，
    # 三库拆分后既读不到也不该读。列序与 kernel 原查询逐字一致（调用方按下标取值）。
    "knowledge_ref_manual_exists": (
        "SELECT COUNT(*) FROM scene_knowledge_ref r "
        "JOIN agent_shared_knowledge k ON r.knowledge_id = k.id "
        "WHERE r.enabled = 1 AND (r.scene_id = ? OR r.scene_id = '') "
        "AND (r.agent_type = ? OR r.agent_type = '') "
        "AND (r.issue_num = ? OR r.issue_num = 0) "
        "AND k.repo_key = ? AND k.source = 'manual' "
        "AND k.status = 'accepted' AND k.archived = 0"),
    "knowledge_ref_agent_rows": (
        "SELECT DISTINCT k.id, k.scope, k.source, k.obs_key, k.file_path, k.content_hash "
        "FROM scene_knowledge_ref r "
        "JOIN agent_shared_knowledge k ON r.knowledge_id = k.id "
        "WHERE r.enabled = 1 AND (r.scene_id = ? OR r.scene_id = '') "
        "AND (r.agent_type = ? OR r.agent_type = '') "
        "AND (r.issue_num = ? OR r.issue_num = 0) "
        "AND k.repo_key = ? AND k.source = 'agent' "
        "AND k.status = 'accepted' AND k.archived = 0"),
    # 仓库默认场景（issue_state 无 Issue 级快照时的回退源）
    "repo_dev_scene": "SELECT dev_scene FROM managed_repos WHERE repo_key=?",
    # 仓库键存在性（issues_center 的镜像仓查找：单键取回原值 / 多键取交集）
    "repo_key_row": "SELECT repo_key FROM managed_repos WHERE repo_key=? LIMIT 1",
    # 仓库 owner/repo 名（webhook 删仓前取原名做级联清理；列序与 runtime 原查询逐字一致）
    "repo_owner_name": "SELECT repo_owner, repo_name FROM managed_repos WHERE repo_key=?",
    # 仓库登记探活（A2A 真伪校验）：原语句只判「有行」，故与 repo_key_row 分开登记——
    # 后者在空键时短路返回空串，空键行若存在语义不同，这里保留逐字 SQL。
    "repo_registered_flag": "SELECT 1 FROM managed_repos WHERE repo_key=? LIMIT 1",
    # 幂等补录（三库拓扑下 runtime 进程无 managed_repos；INSERT OR IGNORE 由
    # mysql_compat 翻译为 INSERT IGNORE，两条后端 rowcount 语义一致：1=新建 / 0=已存在）
    "repo_insert_ignore": (
        "INSERT OR IGNORE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
        "VALUES (?,?,?,?)"),
    # 场景市场（runtime 的场景同步读/写；列序与 scene_sync 原查询逐字一致）
    "scene_official_id_by_name": (
        "SELECT id FROM scene_market WHERE name=? AND source='official' LIMIT 1"),
    "scene_official_row_by_name": (
        "SELECT id, version, content_hash, is_active FROM scene_market "
        "WHERE name=? AND source='official' LIMIT 1"),
    "scene_official_id_names": "SELECT id, name FROM scene_market WHERE source='official'",
    "scene_featured_official_count": (
        "SELECT COUNT(*) FROM scene_market WHERE source='official' AND is_featured=1 AND is_active=1"),
    "scene_set_icon_by_id": "UPDATE scene_market SET icon=?, obs_icon_key=? WHERE id=?",
    # ── 流水线场景 / 托管仓库（runtime 事件管道消费：QA 节点、PR 订阅、部署登记）──
    # 列序与 event_pipeline 原查询逐字一致（调用方按下标取值）；WHERE 通配口径照抄，
    # 包括「不加 is_active」的那条（QA skill 取节点时历史口径就是不过滤启用位）。
    "scene_nodes_by_id": (
        "SELECT nodes_json FROM devops_pipeline_scene WHERE id=?"),
    "scene_nodes_by_repo_scene": (
        "SELECT nodes_json FROM devops_pipeline_scene WHERE repo_key=? AND scene_id=?"),
    "pr_subscription_scenes": (
        "SELECT scene_id, nodes_json, advanced_options FROM devops_pipeline_scene "
        "WHERE repo_key=? AND pr_subscription_enabled=1 AND is_active=1"),
    "scene_active_nodes_by_repo_scene": (
        "SELECT scene_id, nodes_json FROM devops_pipeline_scene "
        "WHERE repo_key=? AND scene_id=? AND is_active=1"),
    "scene_linked_repos": (
        "SELECT linked_repos, advanced_options FROM devops_pipeline_scene "
        "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1"),
    "scene_active_flags": (
        "SELECT is_active FROM devops_pipeline_scene "
        "WHERE scene_id=? AND (repo_key=? OR repo_key='')"),
    # 仓库在用场景计数（api 侧「首次托管是否已有默认场景」判定）。原语句在 api 进程里
    # 用进程主库游标直发，三库拆分后 api 库没有本表（视图 0）→ 1146 被外层 except 吞成
    # 「场景数 0」→ 每次托管都重放 apply_market_scene_by_name（幂等但白跑一遍建场景链）。
    # 谓词/过滤位与调用方原语句逐字一致（保留 is_active=1，停用行不算已存在）。
    "scene_active_count_by_repo": (
        "SELECT COUNT(*) FROM devops_pipeline_scene WHERE repo_key=? AND is_active=1"),
    # 仓库下所有在用场景的 linked_repos（A2A 关联仓信任域）：原语句按 repo_key 全量取
    # 多行，无 LIMIT，列序与 runtime 原查询逐字一致（与上面的单场景 scene_linked_repos 分列）
    "scene_linked_repos_by_repo": (
        "SELECT linked_repos, advanced_options FROM devops_pipeline_scene "
        "WHERE repo_key=? AND is_active=1"),
    # 场景在指定仓库下的在用性（A2A 目标场景存在性快判，列序逐字一致）
    "scene_id_active_by_repo_scene": (
        "SELECT scene_id FROM devops_pipeline_scene "
        "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1"),
    # 跨流水线交办刷新 Issue 场景时回填归属人（uid=0 冲掉旧归属人的事故）
    "scene_created_by_by_repo": (
        "SELECT created_by FROM devops_pipeline_scene "
        "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1"),
    "scene_created_by_generic": (
        "SELECT created_by FROM devops_pipeline_scene "
        "WHERE scene_id=? AND is_active=1 LIMIT 1"),
    # Issue #4486: owning account of a user-scoped scene row
    # (devops_pipeline_scene.user_id). Last fallback when the scene creator has
    # no platform account, so the issue owner is never written as 0.
    "scene_owner_uid_by_repo": (
        "SELECT user_id FROM devops_pipeline_scene "
        "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1"),
    "scene_owner_uid_generic": (
        "SELECT user_id FROM devops_pipeline_scene "
        "WHERE scene_id=? AND is_active=1 LIMIT 1"),
    "scene_deploy_url_set": (
        "UPDATE devops_pipeline_scene SET deploy_url=? "
        "WHERE scene_id=? AND repo_key=? AND is_active=1"),
    "repo_bot_username": (
        "SELECT bot_username FROM managed_repos WHERE repo_key=? AND bot_username!='' LIMIT 1"),
    # 多仓库批量 bot 用户名（runtime 流水线一次取候选仓库的 bot 集合，消 N+1）。
    # 占位符个数由本域按批次补，SQL 文本仍只此一份；`{ph}` 不是表名/列名，不接受调用方拼接。
    "repo_bot_usernames_in": (
        "SELECT bot_username FROM managed_repos "
        "WHERE repo_key IN ({ph}) AND bot_username!=''"),
    "repo_org_id": (
        "SELECT org_id FROM managed_repos WHERE repo_key=? ORDER BY org_id DESC LIMIT 1"),
    "repo_deploy_url_set": "UPDATE managed_repos SET deploy_url=? WHERE repo_key=?",
    # ── 存量场景绑定修复（Issue #541；api/scene_binding_repair.py 一次性迁移）──
    # 三张表都归本域，原实现在 api 进程里用进程主库游标直发：三库拆分后 api 进程库
    # 没有这些表（视图 0）→ 整段扫描被 except 吞成「0 修复」，Issue #541 的修复
    # 静默失效。列序/谓词/排序与原语句逐字照抄（含 is_active=1 与二级 id 排序）。
    "scene_active_official_id_by_name": (
        "SELECT id FROM scene_market "
        "WHERE name=? AND source='official' AND is_active=1 LIMIT 1"),
    "scene_copy_by_market_id": (
        "SELECT scene_id FROM devops_pipeline_scene "
        "WHERE market_scene_id=? AND repo_key=? AND is_active=1 "
        "ORDER BY updated_at DESC, id DESC LIMIT 1"),
    "repo_bound_scene_rows": (
        "SELECT repo_key, dev_scene FROM managed_repos WHERE dev_scene != ''"),
    "repo_dev_scene_set_cas": (
        "UPDATE managed_repos SET dev_scene=? WHERE repo_key=? AND dev_scene=?"),
    # ── 巡检补偿责任链（api/patrol_compensate.py：载入/抢占/回写/回收/捞单）──
    # 列序与补偿模块原查询逐字一致（调用方按下标解包）；写语句一律普通 UPDATE
    # （禁 SQL CASE 与 `||` 拼接：MySQL 默认 sql_mode 下 || 是逻辑 OR）。
    "patrol_finding_row": (
        "SELECT id, kind, task_id, repo_key, issue_id, status "
        "FROM grape_t_patrol_findings WHERE id=?"),
    "patrol_finding_meta": "SELECT action_meta FROM grape_t_patrol_findings WHERE id=?",
    "patrol_finding_set": (
        "UPDATE grape_t_patrol_findings SET status=?, action_meta=?, updated_at=? WHERE id=?"),
    "patrol_finding_claim": (
        "UPDATE grape_t_patrol_findings SET status='claiming', updated_at=? "
        "WHERE id=? AND status='open'"),
    "patrol_findings_stale_claiming": (
        "SELECT id, action_meta FROM grape_t_patrol_findings "
        "WHERE kind='broken_chain' AND status='claiming' "
        "AND (updated_at='' OR updated_at < ?)"),
    "patrol_finding_reopen": (
        "UPDATE grape_t_patrol_findings SET status='open', action_meta=? WHERE id=?"),
    "patrol_findings_open_ids": (
        "SELECT id FROM grape_t_patrol_findings WHERE kind='broken_chain' AND status='open' "
        "AND (action_meta='' OR updated_at < ?) ORDER BY created_at LIMIT ?"),
    # ── GSB 服务注册表（gsb_service_registry 归 mgmt；各域进程共同注册/发现）──
    # 原实现在 kernel 里直连进程主库：单库拓扑正常，三库拓扑下每个域把注册写进自己那个库
    # ——注册不报错、但跨域发现不到（静默失效，不是 1146）。列序与 kernel 原语句逐字一致。
    "gsb_service_upsert": (
        "INSERT OR REPLACE INTO gsb_service_registry "
        "(service_name, base_url, health_url, version, status, last_heartbeat, metadata) "
        "VALUES (?, ?, ?, ?, 'online', ?, ?)"),
    "gsb_service_heartbeat": (
        "UPDATE gsb_service_registry SET last_heartbeat=?, status='online' "
        "WHERE service_name=?"),
    "gsb_service_online_row": (
        "SELECT * FROM gsb_service_registry WHERE service_name=? AND status='online'"),
    "gsb_services_online": (
        "SELECT * FROM gsb_service_registry "
        "WHERE status='online' AND last_heartbeat > ? ORDER BY service_name"),
    # 实例枚举两个变体（是否含离线行）：谓词与原动态拼接出的两条语句逐字一致
    "gsb_instances": (
        "SELECT * FROM gsb_service_registry "
        "WHERE (service_name = ? OR service_name LIKE ?) ORDER BY service_name"),
    "gsb_instances_online": (
        "SELECT * FROM gsb_service_registry "
        "WHERE (service_name = ? OR service_name LIKE ?) "
        "AND status='online' AND last_heartbeat > ? ORDER BY service_name"),
    "gsb_services_all": "SELECT * FROM gsb_service_registry ORDER BY service_name",
    "gsb_services_online_only": (
        "SELECT * FROM gsb_service_registry WHERE status='online' ORDER BY service_name"),
    "gsb_service_mark_offline": (
        "UPDATE gsb_service_registry SET status='offline' WHERE service_name=?"),
    "gsb_service_purge_stale": (
        "UPDATE gsb_service_registry SET status='offline' "
        "WHERE status='online' AND last_heartbeat < ?"),
    # ── 渠道安装表（grape_t_channel_installation 归 mgmt；runtime 侧 IM 路由的读写原语）──
    # 列序与 runtime/routes/im.py 原语句逐字一致（调用方按下标解包）；写语句一律
    # 可移植 `datetime('now')`（MySQL 方言桥翻译），不写 MySQL 专有 NOW()。
    "installation_status_counts": (
        "SELECT status, COUNT(*) FROM grape_t_channel_installation GROUP BY status"),
    "installation_list_all": (
        "SELECT id, channel_type, scope, owner_user_id, repo_key, config, status, updated_at "
        "FROM grape_t_channel_installation ORDER BY updated_at DESC"),
    # 安装枚举来源（runtime/im/engine/installations.py 的 Supervisor installation_provider）。
    # 八列、列序与原语句逐字一致（调用方按下标解包；config 原文由调用方 json.loads，本层不解析）。
    # 原语句无 ORDER BY，这里也不排序：「枚举顺序」由调用方哈希环归属决定，加排序会改变
    # 扫描口径（首轮接管顺序），属行为变更而非归位。
    "installation_provider_active_rows": (
        "SELECT id, channel_type, scope, owner_user_id, repo_key, config, "
        "config_fingerprint, status FROM grape_t_channel_installation "
        "WHERE status='active'"),
    "installation_owner_by_id": (
        "SELECT scope, owner_user_id, repo_key FROM grape_t_channel_installation WHERE id=?"),
    "installation_detail_by_id": (
        "SELECT channel_type, scope, owner_user_id, repo_key, config "
        "FROM grape_t_channel_installation WHERE id=?"),
    "installation_update_status": (
        "UPDATE grape_t_channel_installation SET status=?, updated_at=datetime('now') "
        "WHERE id=?"),
    "installation_update_config_fp": (
        "UPDATE grape_t_channel_installation SET config=?, config_fingerprint=?, "
        "updated_at=datetime('now') WHERE id=?"),
    "installation_active_configs_by_type": (
        "SELECT config FROM grape_t_channel_installation "
        "WHERE channel_type=? AND status='active'"),
    # chat.py 解绑清理的三条（原在 runtime/routes/chat.py 直发 SQL，或走
    # engine_wiring._connect 的 runtime 库句柄）。列序/谓词与原语句逐字一致：
    # 引用判定「不含本人这条」用 NOT (scope='user' AND owner_user_id=?)，与
    # 原 `AND NOT (scope='user' AND owner_user_id=?)` 同义（可移植方言，两条后端都可执行）。
    "installation_other_refs_count": (
        "SELECT COUNT(*) FROM grape_t_channel_installation "
        "WHERE legacy_app_id=? AND status='active' "
        "AND NOT (scope='user' AND owner_user_id=?)"),
    "installation_holders_by_app": (
        "SELECT scope, owner_user_id FROM grape_t_channel_installation "
        "WHERE legacy_app_id=? AND status='active'"),
    "installation_user_channels": (
        "SELECT channel_type, status, config FROM grape_t_channel_installation "
        "WHERE scope='user' AND owner_user_id=? AND status IN ('active','disabled') "
        "ORDER BY updated_at DESC"),
    # VOD Bot 导航（runtime/im/vod_handler_async.py）：仓库轨安装的两个反查口。
    # 原实现在 runtime 进程里用进程主库直发 SQL —— 三库拓扑下 runtime 库没有本表（视图 0）
    # → 1146 被调用方 `except: return set()/[]` 吞成「该仓库未配置本 bot 的 VOD」
    # 与「/repo 无候选」。谓词/列序/COALESCE 空值过滤逐字照抄（不加 ORDER BY：
    # 原语句是 DISTINCT 无序，分页顺序与原来同口径，不擅自改）。
    "installation_repo_app_ids": (
        "SELECT legacy_app_id FROM grape_t_channel_installation "
        "WHERE scope='repo' AND repo_key=? AND status='active' "
        "AND COALESCE(legacy_app_id,'')<>''"),
    "installation_repo_keys_by_app": (
        "SELECT DISTINCT repo_key FROM grape_t_channel_installation "
        "WHERE scope='repo' AND status='active' AND legacy_app_id=? "
        "AND COALESCE(repo_key,'')<>''"),
    # ── IM 通知扇出目标解析（runtime/im/notify.py；任意拓扑）──
    # 原实现两处只读都走 engine_wiring._connect()（钉 runtime 库的 IM 句柄）读本域两张表：
    # 三库拓扑下该库没有这两张表（视图 0）→ 1146，被调用点 `except → log.warning → 返回
    # 空列表/空串` 吞成「该用户没有可通知渠道」，通知扇出整体静默失效。列序/谓词/排序逐字照抄，
    # 不新增 is_active/status 之外的过滤（原语句也没有），id 原值不在这里转 str（调用方同前）。
    "installation_user_active_rows": (
        "SELECT id, channel_type, config FROM grape_t_channel_installation "
        "WHERE scope='user' AND owner_user_id=? AND status='active' "
        "ORDER BY updated_at DESC"),
    # 扫码换新机器人后退役旧安装用：按 app 定位刚 upsert 出来的那条，以及迁身份时列旧行
    "installation_user_id_by_app": (
        "SELECT id FROM grape_t_channel_installation "
        "WHERE legacy_app_id=? AND scope='user' AND owner_user_id=? AND status='active' "
        "ORDER BY updated_at DESC LIMIT 1"),
    "installation_sender_identities": (
        "SELECT platform_user_id, platform_stable_user_id, user_id "
        "FROM grape_t_channel_sender_identity WHERE installation_id=?"),
    "chat_binding_p2p_channels": (
        "SELECT channel_chat_id FROM grape_t_channel_chat_session_binding "
        "WHERE installation_id=? AND chat_type='p2p' AND channel_chat_id<>'' "
        "ORDER BY updated_at DESC"),
    # 扫码接入任务删除（含 app_secret/qr_url 敏感数据；飞书专属链路）
    "onboard_task_delete_by_app": "DELETE FROM feishu_onboard_task WHERE app_id=?",
    # ── IM 身份解析 / 巡检执行卡（runtime/im/handler_async.py）──
    # 四张表（渠道身份、渠道安装、巡检任务、流水线场景）都归本域：原实现在 runtime 进程里
    # 用进程主库游标直发 SQL，三库拓扑下本域表不在该库（视图 0）→ 1146 被内部 except 吞成
    # 「查不到用户 / 无场景」。身份反查的两表 JOIN 不跨域，仍留一条；巡检执行行与任务表
    # 的跨域 JOIN 已由调用方拆成「runtime 取执行行 + 本域取简报」。谓词/列序逐字照抄
    # （含 D105 的字符串哨兵 '0'：TEXT 列 `>0` 在 MySQL 恒假）。
    "sender_identity_user_by_app": (
        "SELECT i.user_id FROM grape_t_channel_sender_identity i "
        "JOIN grape_t_channel_installation ci ON ci.id=i.installation_id "
        "WHERE ci.legacy_app_id=? AND i.platform_user_id=? "
        "AND i.user_id IS NOT NULL AND i.user_id != '' AND i.user_id != '0' LIMIT 1"),
    "installation_owner_by_app_user_scope": (
        "SELECT owner_user_id FROM grape_t_channel_installation "
        "WHERE legacy_app_id=? AND scope='user' "
        "AND owner_user_id IS NOT NULL AND owner_user_id<>'' LIMIT 1"),
    "autopilot_task_brief_row": (
        "SELECT repo_key, name FROM autopilot_tasks WHERE id=? LIMIT 1"),
    # Issue #5456：字段级审计按列名取 custom_fields，避免调用方按行序魔法下标解析
    # （列序变更会静默错位）。
    "autopilot_task_custom_fields_row": (
        "SELECT custom_fields FROM autopilot_tasks WHERE id=? LIMIT 1"),
    "scene_names_by_repo": (
        "SELECT scene_id, name FROM devops_pipeline_scene "
        "WHERE repo_key=? AND is_active=1 ORDER BY name"),
    # ── 巡检任务调度（runtime/engine/scheduler.py）──
    # 任务表 + 订阅表同属本域，订阅那条 JOIN 不跨域、整条保留。列序/谓词与原语句逐字一致；
    # 写语句只用 `?` 占位符，时间值由调用方在 Python 侧算好传入（不写 NOW()）。
    "autopilot_subscribers_by_task": (
        "SELECT s.user_id, t.name, t.repo_key FROM autopilot_subscriptions s "
        "JOIN autopilot_tasks t ON s.task_id=t.id WHERE s.task_id=?"),
    "autopilot_tasks_enabled_full": (
        "SELECT id, name, repo_key, agent_type, instruction, skill_name, "
        "cron, max_retry, created_by, engine_runtime_ids, custom_fields, work_branch, engine_runtime_uids, "
        "consecutive_failures, last_error_code, offline_since, backoff_until, circuit_paused, "
        # Issue #3733：状态三列**追加在末尾**——原有 r[0..12] 下标解包保持不变
        "dispatch_state, dispatch_state_reason, dispatch_state_at "
        "FROM autopilot_tasks WHERE enabled=1"),
    "autopilot_task_full_row": (
        "SELECT id, name, repo_key, agent_type, instruction, skill_name, "
        "cron, max_retry, created_by, engine_runtime_ids, custom_fields, work_branch, engine_runtime_uids, "
        "consecutive_failures, last_error_code, offline_since, backoff_until, circuit_paused, "
        "dispatch_state, dispatch_state_reason, dispatch_state_at "
        "FROM autopilot_tasks WHERE id=?"),
    # Issue #3733：状态写入（幂等）。`AND dispatch_state<>?` 让「状态未变更」返回 0 行——
    # 并发多副本同时发现同一空指令任务时，只有一处 UPDATE 命中，日志只在那一处留痕；
    # 重启/重复写入也不会刷新 dispatch_state_at（该列是状态进入时刻）。
    "autopilot_dispatch_state_set": (
        "UPDATE autopilot_tasks SET dispatch_state=?, dispatch_state_reason=?, "
        "dispatch_state_at=?, updated_at=? WHERE id=? AND dispatch_state<>?"),
    "autopilot_task_last_run": "SELECT last_run_at FROM autopilot_tasks WHERE id=?",
    "autopilot_run_info_set": (
        "UPDATE autopilot_tasks SET last_run_at=?, next_run_at=?, updated_at=? WHERE id=?"),
    # Issue #3800：环境性失败的退避/熔断状态。运行时间与失败状态同一条 UPDATE 落库——
    # 拆两次跨域写会出现「状态写了、下次运行时间没写」的半写窗口。占位符顺序即调用方
    # 参数顺序（set/clear 各自成条，语义自解释）。
    "autopilot_failure_state_set": (
        "UPDATE autopilot_tasks SET last_run_at=?, next_run_at=?, consecutive_failures=?, "
        "last_error_code=?, offline_since=?, backoff_until=?, circuit_paused=?, updated_at=? "
        "WHERE id=?"),
    "autopilot_failure_state_clear": (
        "UPDATE autopilot_tasks SET next_run_at=?, consecutive_failures=0, last_error_code='', "
        "offline_since='', backoff_until='', circuit_paused=0, updated_at=? WHERE id=?"),
    # ── 事件知识清理 + 账户名解析（runtime/routes/events.py：原「mgmt_lib 优先 + 本地兜底 SQL」
    # 的兜底侧与引擎 scope 子查询上移；列序/谓词与原语句逐字一致，写语句不含 SQL 专有语法）──
    "knowledge_obs_keys_scoped": (
        "SELECT obs_key FROM agent_shared_knowledge "
        "WHERE repo_key=? AND scope=? AND agent_type=? AND issue_num=? "
        "AND obs_key!='' AND obs_key IS NOT NULL"),
    "knowledge_ids_scoped_portable": (
        "SELECT id FROM agent_shared_knowledge "
        "WHERE repo_key=? AND scope=? AND agent_type=? AND issue_num=?"),
    "knowledge_delete_scoped": (
        "DELETE FROM agent_shared_knowledge "
        "WHERE repo_key=? AND scope=? AND agent_type=? AND issue_num=?"),
    # ── baseline 知识 upsert + 全局 ref（runtime/project_info/builder 的本地兜底路径）──
    # 原实现是「进程主库游标读 id → UPDATE / INSERT → 取 lastrowid → 再补一条
    # scene_knowledge_ref」，三库拓扑下进程库没有这两张表（视图 0 → 1146），
    # 异常被外层 except 吞成「只写了 OBS + 本地文件」，知识行与场景关联静默缺失。
    # 谓词与列序与 builder 原语句逐字一致（id 查询仍靠 fetchone() 取首行，不额外加 LIMIT，
    # 与原实现同口径）；写语句无 SQL 专有语法（无 NOW() / ON DUPLICATE / 库名前缀）。
    "knowledge_baseline_id_any": (
        "SELECT id FROM agent_shared_knowledge "
        "WHERE repo_key=? AND scope='baseline' AND name=? AND archived=0"),
    "knowledge_baseline_refresh": (
        "UPDATE agent_shared_knowledge SET status='accepted', obs_key=?, content_hash=?, "
        "created_by='system', source='system', name=?, description=? WHERE id=?"),
    "knowledge_baseline_insert_any": (
        "INSERT INTO agent_shared_knowledge "
        "(scope, repo_key, agent_type, issue_num, file_path, status, obs_key, content_hash, "
        "created_by, source, name, description) "
        "VALUES ('baseline', ?, '', 0, ?, 'accepted', ?, ?, 'system', 'system', ?, ?)"),
    # baseline 全局关联：scene_id='' / agent_type='' / issue_num=0 / created_by='system'
    # 全是原语句的常量；OR IGNORE 由 mysql_compat 翻译为 INSERT IGNORE（rowcount 1=新建 / 0=已存在）
    "knowledge_baseline_ref_ensure": (
        "INSERT OR IGNORE INTO scene_knowledge_ref "
        "(knowledge_id, scene_id, agent_type, issue_num, enabled, created_by) "
        "VALUES (?, '', '', 0, 1, 'system')"),
    "account_username_by_id": "SELECT username FROM grape_accounts WHERE id=? LIMIT 1",
    # ── 个人账号（`user_accounts`，与登录账号 `grape_accounts` 是**两张表**）──
    # 原消费点是 runtime/pipeline/account_env 的 autopilot「任务创建者」解析：lib 侧走
    # `user_accounts_e2eb04`，lib 不可用时留了一段本地兜底 SQL —— 兜底句正是跨域引用
    # 的来源，且三库拓扑下 runtime 进程库没有 user_accounts（视图 0 → 1146）。
    # 语句逐字照抄原兜底句（无 LIMIT、无 is_disabled/is_active 过滤：任务创建者即便是
    # 已停用账号也要回原名，由调用方的形态校验决定是否采用）。
    # 不可复用 `account_username_by_id`：那张表是登录账号，同 id 空间不同表。
    # 历史 user_accounts 现网 0 行，读它只会返回空；统一读权威账号表
    "user_account_username_by_id": "SELECT username FROM grape_accounts WHERE id=?",
    # ── 引擎 scope / claim 过滤取账号 id（runtime/engine/service.py 两处「lib 优先 + 本地兜底」）──
    # 原实现是双分支：lib 侧走 `grape_accounts_0b3fdc`（严格大小写）/ `grape_accounts_d0ac07`
    # （LOWER 双侧），兜底侧是调用方进程主库上的同一段 SQL —— 三库拓扑下进程库没有
    # grape_accounts（视图 0 → 1146，被外层 except 吞成「引擎不可达」/「uid=0」），
    # 且同一判定在两种拓扑下答案不一致。上移后两条拓扑跑同一份语句。
    # `valid`：保留原 0b3fdc 兜底的「id 必须有效」过滤（历史 int 主键的 ''/'0' 哨兵），
    # 大小写取向与账号域自身口径一致（`username_lower` / `get_account_id_by_username`，
    # D32 #348 已把同一判定定为大小写不敏感）。
    "account_id_by_username_valid": (
        "SELECT id FROM grape_accounts WHERE LOWER(username)=LOWER(?) "
        "AND id IS NOT NULL AND id NOT IN ('', '0') LIMIT 1"),
    # `ci`：逐字照抄 d0ac07（无 LIMIT、无 id 过滤，首行由 fetchone() 语义决定，
    # 收紧会改变 claim 的 user scope 过滤结果）。
    "account_id_by_username_ci": "SELECT id FROM grape_accounts WHERE LOWER(username)=LOWER(?)",
    # `ci_limit1`：runtime 注册回填 owner_id 的兜底句（`SELECT id FROM grape_accounts
    # WHERE LOWER(username)=LOWER(?) LIMIT 1`）逐字上移——那句原先是 runtime 进程主库
    # 上的跨域 SQL。与上面的 `ci` **不合并**：`LIMIT 1` 是原语句的一部分（同表同名
    # 多行时首行即答案），收紧/放宽都会改「注册回填拿到哪一行」的口径。
    "account_id_by_username_ci_limit1": (
        "SELECT id FROM grape_accounts WHERE LOWER(username)=LOWER(?) LIMIT 1"),
    # baseline 知识文件行（project-info 的 OBS 分支）：原 `list_baseline_knowledge_files` 是
    # 只对自有 DSN 可用的 `%s` 查法，单库拓扑走调用方本地兜底 SQL（跨域引用来源）；
    # 列序 / 谓词 / ORDER BY id DESC 与原语句逐字一致。
    "knowledge_baseline_files": (
        "SELECT file_path, obs_key FROM agent_shared_knowledge "
        "WHERE repo_key=? AND scope='baseline' AND obs_key!='' AND obs_key IS NOT NULL "
        "AND archived=0 ORDER BY id DESC"),
    # ── 仓库级 bot token 与登录名（kernel/token_resolver 第 2 级策略）──
    # 原实现在 kernel 里直连进程主库：三库拓扑下进程库没有 managed_repos（无视图 → 1146，
    # 均被内部 except 吞成「无凭据」/「未过期」），或存在同表副本时静默按副本判定。
    # legacy 列名由本域白名单挑选（bot_<provider>_token 只对 gitcode/github 存在物理列），
    # 谓词与列序与原 SQL 逐字一致。
    "repo_bot_token_legacy_gitcode": (
        "SELECT bot_gitcode_token FROM managed_repos "
        "WHERE repo_key=? AND bot_gitcode_token IS NOT NULL AND bot_gitcode_token!='' LIMIT 1"),
    "repo_bot_token_legacy_github": (
        "SELECT bot_github_token FROM managed_repos "
        "WHERE repo_key=? AND bot_github_token IS NOT NULL AND bot_github_token!='' LIMIT 1"),
    "repo_bot_token_status": "SELECT bot_token_status FROM managed_repos WHERE repo_key=? LIMIT 1",
    "repo_bot_token_status_set": "UPDATE managed_repos SET bot_token_status=? WHERE repo_key=?",
    # Issue #6677：凭据级健康（user_credentials，mgmt 域）。
    # 按归一形态 (user_id, provider, kind) 定位单行；空值=未知（存量不回填）。
    "user_credential_health_get": (
        "SELECT health, health_reason, checked_at FROM user_credentials "
        "WHERE user_id=? AND provider=? AND COALESCE(kind,'')=? LIMIT 1"),
    "user_credential_health_set": (
        "UPDATE user_credentials SET health=?, health_reason=?, checked_at=? "
        "WHERE user_id=? AND provider=? AND COALESCE(kind,'')=?"),
    # 读托管仓的推送凭据归属：路径 B 看 host_user_id，路径 A 看仓库级 bot 状态。
    "managed_repo_credential_target": (
        "SELECT COALESCE(host_user_id,''), COALESCE(bot_token_status,'') "
        "FROM managed_repos WHERE repo_key=? LIMIT 1"),
    # 用户 token 原始值（token_resolver 的 read_stored_token：读侧解密在调用方，
    # 本域只交出密文；status IN (1, 4) 覆盖「正常 + 标记过期」两种存量口径）
    "ei_stored_access_token": (
        "SELECT access_token FROM external_identities "
        "WHERE grape_user_id=? AND provider=? AND status IN (1, 4) LIMIT 1"),
    # 同表两列原值（api/deps.py 的 OAuth 取 token / 预刷新判定；status 由调用方判定语义）。
    # 原实现在 api 进程主库直发 SQL：三库拓扑下 api 库没有 external_identities（视图 0 → 1146），
    # 被外层 except 吞成「无 token」/「不预刷新」。列序、谓词、无 LIMIT（fetchone 取首行）逐字照抄。
    "ei_oauth_token_status": (
        "SELECT access_token, status FROM external_identities "
        "WHERE grape_user_id=? AND provider=? AND status IN (1, 4)"),
    "ei_token_expires_at": (
        "SELECT token_expires_at FROM external_identities "
        "WHERE grape_user_id=? AND provider=? AND status IN (1, 4)"),
    # 凭据失效标记（runtime/vcs/oauth_401_retry 的 invalid_grant 流程写入）。
    # 原实现是「mgmt lib + 幂等意图」优先、单库拓扑落回 runtime 侧本地 UPDATE ——
    # 兜底句正是跨域表引用来源，且自有 DSN 拓扑下进程库没有该表（无视图 → 1146，
    # 被 except 吞成「标记失败」）。语句上移后两条拓扑跑同一份 SQL；谓词逐字照抄
    # （只改 status=1 的行，status=4 不重复计数，rowcount 语义不变）。
    "ei_expire_mark": (
        "UPDATE external_identities SET status=4 "
        "WHERE grape_user_id=? AND provider=? AND status=1"),
    # ── 代发内容台账（kernel/outbound_ledger；outbound_content_ledger 归 mgmt）──
    # 原实现在 kernel 里用进程主库游标直发 SQL：三库拓扑下进程库没有该表（视图 0 → 1146），
    # 写侧记账被内部 except 吞成 False（只剩进程内 TTL 集合，跨进程/重启即漏拦），
    # 读侧异常同样被吞成「放行」——台账这道防线整体失效且只在日志里可见。
    # 列序与谓词逐字照抄原语句；时间比较的截止值由调用方在 Python 侧算好传参
    # （不写 NOW() / datetime('now','-N days') 之类专有/修饰符方言）。
    "outbound_ledger_insert": (
        "INSERT OR IGNORE INTO outbound_content_ledger "
        "(provider, repo_key, content_type, content_id, issue_number, actor_identity, "
        " origin_channel, origin_task, content_hash, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)"),
    "outbound_ledger_purge_before": (
        "DELETE FROM outbound_content_ledger WHERE created_at < ?"),
    # Issue #4965：owner 受控清除自循环标记时按事件坐标删除对应台账命中行。
    "outbound_ledger_delete_by_cid": (
        "DELETE FROM outbound_content_ledger WHERE provider=? AND repo_key=? "
        "AND content_type=? AND content_id=?"),
    "outbound_ledger_exists_edit": (
        "SELECT 1 FROM outbound_content_ledger WHERE provider=? AND repo_key=? "
        "AND content_type=? AND content_id=? AND content_hash=? LIMIT 1"),
    "outbound_ledger_exists_within": (
        "SELECT 1 FROM outbound_content_ledger WHERE provider=? AND repo_key=? "
        "AND content_type=? AND content_id=? AND created_at>=? LIMIT 1"),
    "outbound_ledger_exists_id": (
        "SELECT 1 FROM outbound_content_ledger WHERE provider=? AND repo_key=? "
        "AND content_type=? AND content_id=? LIMIT 1"),
    "outbound_ledger_row_by_hash": (
        "SELECT content_id FROM outbound_content_ledger WHERE provider=? "
        "AND content_hash=? AND repo_key=? LIMIT 1"),
    # 端到端全 AI：PR 代发台账的 origin_task 即「建这条 PR 的任务」——供 merge 端点判定
    # 「同任务自审自合」（PR 由本任务创建 → 本任务不得合并）。老台账行 origin_task 为空，
    # 调用方按「无记录」处理（fail-open + 告警），不追溯存量。
    "outbound_ledger_origin_task": (
        "SELECT origin_task FROM outbound_content_ledger WHERE provider=? AND repo_key=? "
        "AND content_type=? AND content_id=? LIMIT 1"),
    # Issue #6911：同会话对该 PR 的成功写事件，供 PR 元数据写守卫作归属旁证。
    # PR 号与 Issue 号是两个独立号段：建 PR 按 content_type=pr 记 PR 号（content_id）；
    # 改 PR / PR 评论另记 content_type=pr_write + issue_number=PR 号。Issue 目标评论记
    # issue_comment + Issue 号，天然不会命中本查询。
    "outbound_ledger_session_touched_pr": (
        "SELECT 1 FROM outbound_content_ledger WHERE provider=? AND repo_key=? "
        "AND origin_task=? AND ((content_type='pr' AND content_id=?) "
        "OR (content_type='pr_write' AND issue_number=?)) LIMIT 1"),
    # ── 反馈状态联动（api/feedback_status.py；user_feedback 归 mgmt）───────────
    # 原实现在 api 进程主库直发 SQL：三库拓扑下 user_feedback 在 mgmt 库（视图 0）→
    # 1146 被两处顶层 except 吞成「0 条更新」，反馈状态联动（#673）整体静默失效。
    # 谓词/列序/ORDER BY 逐字照抄；`?` 占位符，两条拓扑同一份 SQL。
    # 内连接那条原语句是 `user_feedback ⋈ issue` 跨域 JOIN，拆分后本域只出左表页，
    # 右表（issue，runtime 域）由调用方用 `issue_stage_status_rows` 取回后做 Python 内连接；
    # `id > ?` 是拆分引入的键集分页锚点（ORDER BY id 不变，最终行集合与 LIMIT 口径一致）。
    "feedback_external_sync_rows": (
        "SELECT f.id, f.status, f.repo_key, f.issue_number, f.issue_url, f.handler_name "
        "FROM user_feedback f "
        "WHERE f.source='user' AND f.issue_url!='' "
        "AND (f.issue_id IS NULL OR f.issue_id=0) AND f.is_deleted=0 "
        "AND f.status NOT IN ('closed') "
        "AND f.id > ? ORDER BY f.id LIMIT ?"),
    # 外部联动原实现对每行独立提交（`with db_lock: UPDATE; commit`），保持自提交，
    # `is_deleted=0` 守卫同样逐字保留。
    "feedback_external_mark_status": (
        "UPDATE user_feedback SET status=? WHERE id=? AND is_deleted=0"),
    "feedback_internal_sync_page": (
        # 内部联动以 `issue_id` 为唯一关联键，`issue_url` 非其必要条件（后者只服务外部支路）。
        "SELECT f.id, f.status, f.issue_id, f.handler_name FROM user_feedback f "
        "WHERE f.issue_id IS NOT NULL AND f.is_deleted=0 "
        "AND f.id > ? ORDER BY f.id LIMIT ?"),
    # 内部联动原语句没有任何 is_deleted 守卫（已转换行的回写不看软删标记），照抄。
    "feedback_internal_set_status": "UPDATE user_feedback SET status=? WHERE id=?",
    # ── 反馈 → Issue 转换（api/feedback_issue_converter.py；user_feedback 归 mgmt）──
    # 原实现在 api 进程主库直发（`_fetch_pending` 读 + 组内逐行回写）：三库拓扑下
    # api 进程库没有 user_feedback（视图 0 → 1146），待转换队列恒空、转换器整体停摆。
    # 列序（16 列，末列为 Issue #3731 的连续失败轮次）/ 谓词 / ORDER BY / LIMIT
    # 逐字照抄；只用 `?` 占位符。
    # 入选口径：未转换（issue_url='')、未软删，且 source='agent' 或 source='user'
    # 且带仓库上下文（repo_key 非空，Issue #673）。
    # 内部 issue_id 与待建单互斥：已挂单的行其内部 Issue 就是转换目标，不得再建单，
    # 否则「既有 Issue 已关闭 + 同标题无开放单」会给同一反馈另开重复单。官方支路
    # （feedback_routes_to_official）例外——其转换目标是官方技能仓的新单，内部 issue_id
    # 只是任务归属，不构成「已挂单」，仍需入队建官方单。
    # 官方路由组件集合由 _OFFICIAL_FEEDBACK_SCOPES / _OFFICIAL_FEEDBACK_KINDS 单源驱动，
    # 与 feedback_routes_to_official() 同口径（Issue #7025）。
    "feedback_pending_rows": (
        "SELECT id, repo_key, task_id, agent_type, skill_name, skill_scope, "
        "title, description, fail_summary, event_seq, issue_id, issue_number, feedback_kind, "
        "source, username, convert_fail_count "
        "FROM user_feedback WHERE issue_url='' AND is_deleted=0 "
        "AND COALESCE(conversion_state,'')='' "
        "AND ((issue_id IS NULL OR issue_id=0) "
        f"     OR (source='agent' AND ({_official_scope_clause} "
        f"         OR LOWER(COALESCE(feedback_kind,'')) IN ({_official_kind_list})))) "
        "AND (source='agent' OR (source='user' AND COALESCE(repo_key,'')!='')) "
        "ORDER BY id LIMIT ?"),
    # 回写守卫 `issue_url=''` 逐字保留：已转换行不被二次覆盖（重放 / 并发安全）。
    # Issue #3731：建单成功即清零连败计数（同一条语句，避免多一次往返）。
    "feedback_mark_converted": (
        "UPDATE user_feedback SET issue_url=?, issue_number=?, converted_at=?, "
        "convert_fail_count=0 "
        "WHERE id=? AND issue_url=''"),
    # 占位（claim）：把空 issue_url 改成本次 worker 的占位值，单条条件 UPDATE 即领走该行。
    # 多进程 / 多机（共享同一库）下只有一个能 rowcount=1，这就是跨进程去重的那道闸。
    "feedback_claim_row": (
        "UPDATE user_feedback SET issue_url=? "
        "WHERE id=? AND COALESCE(issue_url,'')=''"),
    # 占位回收（失败放回 / 过期清理）：只清掉当前的占位值，已转换行不受影响。
    "feedback_release_claim": (
        "UPDATE user_feedback SET issue_url='' WHERE id=? AND issue_url LIKE ?"),
    # 列出当前所有占位行（前缀 LIKE），供过期回收逐个判定。
    "feedback_list_claims": (
        "SELECT id, issue_url FROM user_feedback WHERE issue_url LIKE ?"),
    # 回写时同时接受「空」与「本次占位」：占位挡着自己回写会让建出来的单永远记不上。
    # Issue #3731：与 feedback_mark_converted 同步清零连败计数。
    "feedback_mark_converted_from_claim": (
        "UPDATE user_feedback SET issue_url=?, issue_number=?, converted_at=?, "
        "convert_fail_count=0 "
        "WHERE id=? AND (issue_url='' OR issue_url LIKE ?)"),
    # Issue #3731：累计一次转换失败轮次（路由解析 / 无 token / 建单失败统一口径），
    # 达阈值由调用方升级 ERROR；成功后由上面两条回写语句清零。
    "feedback_bump_convert_fail": (
        "UPDATE user_feedback SET convert_fail_count=COALESCE(convert_fail_count,0)+1 "
        "WHERE id=?"),
    "feedback_convert_fail_count": (
        "SELECT convert_fail_count FROM user_feedback WHERE id=?"),
    # ── 反馈→Issue 去重限流台账（grape_t_feedback_issue_quota，mgmt 归属）──
    # 指纹判定住在 api/feedback_defect_fp.py；本域只做配额台账与行状态回写。
    # 窗口按自然日切（调用方算好 window_start='YYYYMMDD' 传入，避免方言日期函数）。
    "feedback_issue_quota_get": (
        "SELECT cnt FROM grape_t_feedback_issue_quota "
        "WHERE quota_key=? AND window_start=?"),
    # 原子自增（只有未达上限才 +1）：rowcount=1 表示本次占到位，0 表示已达上限。
    "feedback_issue_quota_bump": (
        "UPDATE grape_t_feedback_issue_quota SET cnt=cnt+1, updated_at=? "
        "WHERE quota_key=? AND window_start=? AND cnt<?"),
    # 补 0 行：`INSERT OR IGNORE` 由 mysql_compat 翻成 `INSERT IGNORE`，两后端都是
    # 单语句原子写——并发首建同一 (window_start, quota_key) 时后者静默 0 行，不会
    # 抛 1062/1213（`INSERT ... SELECT ... WHERE NOT EXISTS` 在 MySQL 是快照读，
    # 并发下会撞唯一键/间隙锁）。
    "feedback_issue_quota_insert": (
        "INSERT OR IGNORE INTO grape_t_feedback_issue_quota "
        "(quota_key, window_start, cnt, updated_at) VALUES (?, ?, 0, ?)"),
    # 建单失败回滚占位（先占位后建单：失败不能吃掉这一格的配额）。
    "feedback_issue_quota_release": (
        "UPDATE grape_t_feedback_issue_quota SET cnt=cnt-1, updated_at=? "
        "WHERE quota_key=? AND window_start=? AND cnt>0"),
    "feedback_issue_quota_purge": (
        "DELETE FROM grape_t_feedback_issue_quota WHERE window_start<?"),
    # 迁移未收敛时的探针：表或列缺失 → 转换器要 ERROR 告警并停摆，不能静默空转。
    "feedback_quota_probe_table": (
        "SELECT cnt FROM grape_t_feedback_issue_quota LIMIT 1"),
    "feedback_quota_probe_column": (
        "SELECT conversion_state FROM user_feedback LIMIT 1"),
    # 限流跳过：清掉占位、标记 conversion_state='throttled'，行留在库里可查，
    # 且不再进入待转换队列（feedback_pending_rows 已加 conversion_state 过滤）。
    # `issue_url=''` 也放行：FEEDBACK_CLAIM=0 时不写占位，否则同组行永远标不上（QA I2）。
    "feedback_mark_throttled": (
        "UPDATE user_feedback SET issue_url='', conversion_state='throttled', "
        "handler_name=?, handler_remark=?, handled_at=? "
        "WHERE id=? AND (issue_url='' OR issue_url LIKE ?)"),
    # 指纹落库（排障/统计用；不影响入选口径）。
    "feedback_set_defect_fp": (
        "UPDATE user_feedback SET defect_fp=? WHERE id=?"),
    # ── 登录白名单（kernel/config.py 的登录判定；login_whitelist 归 mgmt）────────
    # 原实现在 kernel 里用进程主库游标直发：三库拓扑下进程库没有 login_whitelist
    # （无视图 → 1146），被 `_is_login_whitelist_enabled` / `is_user_allowed` 的
    # except 吞成「默认关闭」/「降级文件」，白名单开关在独立部署下整体失效。
    # 列序（COUNT(*) / 常量 1）、谓词、LOWER() 大小写口径逐字照抄。
    "login_whitelist_count": "SELECT COUNT(*) FROM login_whitelist",
    "login_whitelist_row_match": (
        "SELECT 1 FROM login_whitelist WHERE provider=? AND LOWER(username)=LOWER(?)"),
    # ── 事件动作过滤器（api/event_rule 的 L1 准入判定）：列集三条变体 ──
    # 列序与原 api 侧三条 SELECT 逐字一致（恒 8 列）；`block_changes` / `vcs_source` 是
    # 迁移期补列（`_ensure_column`），缺列时用字面量 '' 占位 —— 与原来「列不存在就查常量
    # 空串」同义，只是把三份 SQL 收在本域。探测列名只用 `LIMIT 0` 的元数据，不读数据。
    "event_action_filter_columns": "SELECT * FROM event_action_filter LIMIT 0",
    "event_action_filter_enabled": (
        "SELECT event_type, action, allow, actor, require_changes, block_changes, "
        "handle_side_effect, vcs_source FROM event_action_filter "
        "WHERE enabled=1 ORDER BY priority, id"),
    "event_action_filter_enabled_no_vcs": (
        "SELECT event_type, action, allow, actor, require_changes, block_changes, "
        "handle_side_effect, '' FROM event_action_filter "
        "WHERE enabled=1 ORDER BY priority, id"),
    "event_action_filter_enabled_legacy": (
        "SELECT event_type, action, allow, actor, require_changes, '', "
        "handle_side_effect, '' FROM event_action_filter "
        "WHERE enabled=1 ORDER BY priority, id"),
    # ── 渠道租约只读（grape_t_channel_lease 归 mgmt；runtime/im/outbox 的归属过滤）──
    # 与上方 W2 写原语（acquire/renew/release_channel_lease）分开：消费侧只判归属，
    # 不参与抢租约。列序、COALESCE、谓词、ORDER BY updated_at DESC 与字面 LIMIT 200
    # 全部逐字照抄调用方原语句（LIMIT 不做参数化：它是本域对该读口的容量约束）。
    "lease_owner_by_key": (
        "SELECT COALESCE(lease_owner,'') FROM grape_t_channel_lease WHERE lease_key=?"),
    "lease_owned_installations_by_owner": (
        "SELECT installation_id, channel_type FROM grape_t_channel_lease "
        "WHERE lease_owner=? AND installation_id<>'' "
        "ORDER BY updated_at DESC LIMIT 200"),
    # 全集群租约快照（IM 渠道页 connected 口径）：一条查询取回安装 → 持有者/到期。
    # 谓词与 COALESCE 与调用方原语句逐字一致；「是否过期」不在 SQL 判（写侧存在
    # 空格与 ISO 8601 两种口径，字符串比大小会把 ISO 行判成永远未过期），交调用方
    # 解析时间后判定。
    # 读 installation_id 之外还读 lease_key：租约行有两条写入口，`acquire_channel_lease`
    # （runtime public 包装路径）只写 lease_key + channel_type、installation_id 留空，
    # 只按列过滤会让这批「明明有主」的渠道在 IM 页显示成「已配置 · 未连接」。
    "live_channel_lease_owners": (
        "SELECT lease_key, COALESCE(installation_id,''), COALESCE(lease_owner,''), "
        "COALESCE(lease_expires_at,'') "
        "FROM grape_t_channel_lease WHERE COALESCE(lease_owner,'')<>''"),
    # ── 互动卡片台账（grape_t_channel_outbound_card 归 mgmt；runtime/im/engine/
    # outbound_cards 的钉钉 outTrackId → 会话映射）──────────────────────────────
    # 与上方 W3 `upsert_outbound_card`（outbox 投递状态机）**分开登记**：那条是
    # 「不改 payload 的部分更新」（ON DUPLICATE KEY UPDATE 只碰 status/last_error），
    # 这条是卡片台账的「整行替换」（INSERT OR REPLACE），列集也不同 —— 合流会
    # 把 outbox 的 attempt_count/expires_at 一起清掉。列序与原语句逐字一致。
    "outbound_card_put": (
        "INSERT OR REPLACE INTO grape_t_channel_outbound_card "
        "(out_track_id, installation_id, channel_type, channel_chat_id, chat_type, "
        " sender_staff_id, card_template_id) VALUES (?,?,?,?,?,?,?)"),
    "outbound_card_chat_row": (
        "SELECT channel_chat_id, chat_type, sender_staff_id, installation_id, "
        "card_template_id FROM grape_t_channel_outbound_card WHERE out_track_id=?"),
    # ── 审计流水（audit_logs 归 mgmt；insight/observability/events_view 的统一事件视图
    # `audit` 来源，**仅 L2**）──────────────────────────────────────────────────
    # 原实现在 insight 进程主库直发 SQL：三库拓扑下 insight 库没有 audit_logs（视图 0 →
    # 1146），被 `_audit_events` 的 except 吞成「审计来源恒空」且只留一行 warning。
    # 列序 / 谓词 / `ORDER BY seq DESC` / 参数化 LIMIT 与原语句逐字一致；关键字过滤
    # 保留原 `if q:` 的两列 LIKE（event_type / detail），模式值由调用方包通配符后传参。
    "audit_recent_rows": (
        "SELECT id, event_type, user_id, operator_id, ip, created_at, detail "
        "FROM audit_logs ORDER BY seq DESC LIMIT ?"),
    "audit_recent_rows_q": (
        "SELECT id, event_type, user_id, operator_id, ip, created_at, detail "
        "FROM audit_logs WHERE (event_type LIKE ? OR detail LIKE ?) "
        "ORDER BY seq DESC LIMIT ?"),
    # ── 技能分类（skill_category 归 mgmt；runtime/storage/skill_sync 的官方技能同步
    # 需要「启用中的分类」slug→id 映射）────────────────────────────────────────
    # 与 `skill_category_map()` **分开**登记：那条给迁移期回填用（不判 is_active，
    # 只跳过空 slug），这条逐字照抄 skill_sync 原语句的 `WHERE is_active=1` ——
    # 停用的分类不应再把新同步的技能挂上去。列序 `(slug, id)` 与原语句一致。
    "skill_category_active_ids": (
        "SELECT slug, id FROM skill_category WHERE is_active=1"),
    # ── 待认领归属台账（Issue #6125；grape_t_user_attribution_pending 归本域）──────
    # 归因两跳全 miss 时 UPSERT 累计（唯一键 provider+platform_login+repo_key），
    # 认领 / 回填按 (provider, platform_login) 前缀扫主键。时间一律库内 datetime('now')
    # （VARCHAR 台账口径，MySQL 侧由 mysql_compat 翻译为 CAST(NOW() AS CHAR)）。
    # 写路径全部经本域自动提交原语 —— 调用方（runtime 进程）不需要也不应该持有 db_lock。
    "attribution_pending_upsert": (
        "INSERT INTO grape_t_user_attribution_pending "
        "(provider, platform_login, repo_key, miss_count, first_seen_at, last_seen_at, updated_at) "
        "VALUES (?,?,?,1,datetime('now'),datetime('now'),datetime('now')) "
        "ON CONFLICT(provider, platform_login, repo_key) DO UPDATE SET "
        "miss_count=miss_count+1, last_seen_at=excluded.last_seen_at, "
        "updated_at=excluded.updated_at, "
        "claimed_user_id='', claimed_at=''"),
    # 待认领行：按登录名收敛，只取未认领的（新 miss UPSERT 会把 claimed_* 清空重新武装）。
    "attribution_pending_rows_by_login": (
        "SELECT provider, platform_login, repo_key, miss_count, first_seen_at, last_seen_at, "
        "claimed_user_id, backfilled_count FROM grape_t_user_attribution_pending "
        "WHERE provider=? AND platform_login=? AND claimed_user_id='' "
        "ORDER BY repo_key LIMIT ?"),
    # 解析成功时的一次性存在性探针（命中才做回填，避免热路径每事件都跑回填）。
    # 只看「未认领」行：认领/回填之后探针即失效，不会每次命中都重复扫台账。
    "attribution_pending_exists": (
        "SELECT 1 FROM grape_t_user_attribution_pending "
        "WHERE provider=? AND platform_login=? AND claimed_user_id='' LIMIT 1"),
    "attribution_pending_claim": (
        "UPDATE grape_t_user_attribution_pending "
        "SET claimed_user_id=?, claimed_at=datetime('now'), updated_at=datetime('now') "
        "WHERE provider=? AND platform_login=? AND claimed_user_id=''"),
    "attribution_pending_mark_backfilled": (
        "UPDATE grape_t_user_attribution_pending "
        "SET backfilled_count=backfilled_count+?, claimed_user_id=?, "
        "claimed_at=datetime('now'), updated_at=datetime('now') "
        "WHERE provider=? AND platform_login=? AND repo_key=?"),
    # 运维 / 用例可见面（台账行可见 = 验收项之一；provider 作值绑定，不拼 SQL）
    # 两条具名查询而不是 `(?='' OR provider=?)` 万能语句（CS4-14）：空 provider 是全量，
    # 有 provider 是过滤，两种意图各自一条，执行计划也各自稳定。
    "attribution_pending_list": (
        "SELECT provider, platform_login, repo_key, miss_count, first_seen_at, last_seen_at, "
        "claimed_user_id, claimed_at, backfilled_count "
        "FROM grape_t_user_attribution_pending "
        "WHERE provider=? ORDER BY last_seen_at DESC, provider, platform_login LIMIT ?"),
    "attribution_pending_list_all": (
        "SELECT provider, platform_login, repo_key, miss_count, first_seen_at, last_seen_at, "
        "claimed_user_id, claimed_at, backfilled_count "
        "FROM grape_t_user_attribution_pending "
        "ORDER BY last_seen_at DESC, provider, platform_login LIMIT ?"),
}

#: unified_user_mapping 的平台列白名单（列名 → 具名查询）。未知列直接抛错，
#: 与原实现「拼出空列名 → SQL 语法错 → 整函数返回 0」的口径一致，不引入新行为。
_UM_COLUMN_QUERIES: dict[str, str] = {
    "gitcode_user": "um_user_id_by_gitcode_user",
    "github_login": "um_user_id_by_github_login",
}

#: 同一张表的「平台列 → open_id」白名单（channel_directory 的 um 名字域兜底）。
#: 列名由本域挑选，调用方只传 repo_key 推出的列名，不得拼 SQL。
_UM_OPENID_COLUMN_QUERIES: dict[str, str] = {
    "gitcode_user": "um_feishu_open_id_by_gitcode_user",
    "github_login": "um_feishu_open_id_by_github_login",
}

#: 同一张表的「平台列 → feishu_name」白名单（runtime pipeline 责任人展示）。
#: 与 open_id 那张分列：同表同列风格但取值不同，合并会丢「昵称空」与「无 open_id」的区别。
_UM_FEISHU_NAME_COLUMN_QUERIES: dict[str, str] = {
    "gitcode_user": "um_feishu_name_by_gitcode_user",
    "github_login": "um_feishu_name_by_github_login",
}


#: 同一张表的「平台列 → 带登录账号存在性校验的 user_id」白名单（issues_center 优先链：
#: 原 SQL 的 `EXISTS (SELECT 1 FROM grape_accounts ga WHERE ga.id=um.user_id AND ga.status=1)`
#: 属 mgmt 本域子查询，随 SQL 一起留在本域；调用方只传 repo_key 推出的列名）。
_UM_ACCOUNT_COLUMN_QUERIES: dict[str, str] = {
    "gitcode_user": "um_account_user_id_by_gitcode_user",
    "github_login": "um_account_user_id_by_github_login",
}

#: managed_repos 的「仓库级 bot token 列 → 具名查询」白名单（token_resolver 的 legacy
#: 列回落分支）。只有 gitcode/github 有物理列（gitee/gitlab 的平台卡显式置空
#: token_storage_field，调用方在进 SQL 前就已返回）；未登记列抛 KeyError，
#: 由调用方原有 except 捕获后返回空串——与原「拼出不存在的列 → SQL 报错 → 空串」同口径。
_REPO_TOKEN_COLUMN_QUERIES: dict[str, str] = {
    "bot_gitcode_token": "repo_bot_token_legacy_gitcode",
    "bot_github_token": "repo_bot_token_legacy_github",
}

#: login_whitelist 老列兜底（存量列式部署的 `<provider>_username` 物理列）。
#: 列名由本域从 provider 派生并过严格标识符白名单（`[a-z0-9_]`，≤32 字符，与
#: `provider VARCHAR(32)` 同口径）——调用方的 provider 字符串**永不直接拼进 SQL**。
#: 物理列不存在（新装 / 该渠道无老列）与「该渠道无老数据」同口径：返回 False。
_LOGIN_WL_LEGACY_COLUMN_SQL = "SELECT 1 FROM login_whitelist WHERE LOWER({col})=LOWER(?)"
_LOGIN_WL_PROVIDER_RE = re.compile(r"[a-z0-9_]{1,32}")


def _any_sql(name: str) -> str:
    """取具名查询 SQL；未登记抛 KeyError（不静默退回任意 SQL）。"""
    sql = _ANY_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown portable mgmt query: {name}")
    return sql


def read_one_any(name: str, params: tuple = ()) -> Any | None:
    """按具名查询读单行（任意拓扑，可移植方言）。"""
    with _any_cursor() as c:
        c.execute(_any_sql(name), params)
        return c.fetchone()


def read_all_any(name: str, params: tuple = ()) -> list[Any]:
    """按具名查询读多行（任意拓扑，可移植方言）。"""
    with _any_cursor() as c:
        c.execute(_any_sql(name), params)
        return list(c.fetchall() or [])


def read_one_any_read(name: str, params: tuple = ()) -> Any | None:
    """按具名查询读单行（只读免锁通道，供请求读路径使用）。"""
    from src.kernel.bulk_read import reader as _reader
    with _reader("mgmt") as c:
        c.execute(_any_sql(name), params)
        return c.fetchone()


def exec_any(name: str, params: tuple = (), commit: bool = True) -> int:
    """按具名查询执行写语句（任意拓扑，自提交），返回影响行数。

    commit=False（QA CS5-16）：单库/测试拓扑下在进程库连接上执行但**不自行提交**
    ——写并入调用方事务（同一条连接），提交时机由调用方控制；自有 DSN 拓扑下
    连接本就是 autocommit，该参数无效果。默认 True 与既有调用点语义不变。
    """
    with _any_cursor(write=commit) as c:
        cur = c.execute(_any_sql(name), params)
        return int(getattr(cur, "rowcount", 0) or 0)


_PLATFORM_CARD_COLUMNS = (
    "provider", "name", "dialect", "host", "scheme", "pr_web_path", "api_base", "api_auth", "webhook_path",
    "event_header", "webhook_verify", "webhook_dialect", "pr_head_filter", "clone_auth",
    "issue_write_form", "branch_create_form", "create_repo_options", "issue_search",
    "git_tree_family",
    "pr_comment_endpoint", "pr_labels_via_issues", "workflows_write", "legacy_token_symbol",
    "pat_create_url", "token_storage_field", "webhook_token_field", "bot_username",
    "bot_token_status", "bot_checked_at", "owner_fallback", "download_base",
    "user_images_base", "brand_color", "ca_bundle",
    "webhook_action_map", "webhook_body_paths", "webhook_content_key_paths",
    "webhook_redact_keys", "webhook_object_family_paths",
)


def repo_platform_cards(enabled_only: bool = True) -> list[dict]:
    """D109 平台卡行（grape_t_repo_platforms 归 mgmt 域；任意拓扑）。

    runtime（vcs/platform_card）与 insight 需要平台方言/端点描述时走本原语：
    - 拆库拓扑：`read_all_any` 走 mgmt 自有 DSN（lib），读到的才是平台卡真源；
    - 单库/测试拓扑：回落进程主库，行为与拆库前一致。

    返回列见 `_PLATFORM_CARD_COLUMNS`；**凭据列不出域**（bot_token_enc / client_*_enc
    留在 mgmt，取 token 走凭据域原语）。
    """
    rows = read_all_any("repo_platform_cards" if enabled_only else "repo_platform_cards_all")
    return [dict(zip(_PLATFORM_CARD_COLUMNS, tuple(r))) for r in rows]


def mark_repo_platform_bot_status(provider: str, token_status: str,
                                  checked_at: str = "") -> int:
    """把 bot 巡检状态写回平台行（真源；D110 后 bot 归平台行）。

    幂等：同值重复写只更新时间戳；`checked_at` 为空取当前 UTC。
    任意拓扑走 `exec_any`（自有 DSN 直接写 mgmt 库；单库写进程主库）。
    """
    from datetime import datetime, timezone
    now = (checked_at or "").strip() or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return int(exec_any("repo_platform_bot_status_set",
                        (str(token_status or ""), now, now, str(provider or ""))) or 0)


def audit_recent_rows(limit: int, like: str = "") -> list[Any]:
    """审计流水最近 N 条，列序 `(id, event_type, user_id, operator_id, ip, created_at, detail)`。

    insight 统一事件视图的 `audit` 来源（**仅 L2**）原先在 insight 进程主库直发 SQL：
    三库拓扑下那张表在 mgmt 库（视图 0 → 1146），被调用方 except 吞成「审计来源恒空」。
    语句上移后两条拓扑跑同一份 SQL。

    `like` 为空 = 不带关键字谓词（等价原实现 `if q:` 的假分支）；非空时调用方**先包好
    通配符**（`%kw%`）再传入，本函数不再拼值。`limit` 按原语句进 SQL 参数（不做 Python
    侧截断，语义与 `LIMIT ?` 一致）。
    """
    n = int(limit)
    rows = read_all_any("audit_recent_rows_q", (like, like, n)) if like \
        else read_all_any("audit_recent_rows", (n,))
    from src.kernel.audit.privacy import unprotect_row

    cols = ("id", "event_type", "user_id", "operator_id", "ip", "created_at", "detail")
    out: list[Any] = []
    for row in rows:
        rec = unprotect_row(dict(zip(cols, row)))
        out.append(tuple(rec.get(c) for c in cols))
    return out


def login_whitelist_count() -> int:
    """login_whitelist 行数（0 = 未配置任何条目，供「隐式启用 / fail-closed」判定）。

    原 kernel 实现读的是同一进程主库游标；三库拓扑下该表在 mgmt 库（视图 0），
    语句上移后两条拓扑跑同一份 SQL。
    """
    row = read_one_any("login_whitelist_count")
    return int(row[0] or 0) if row else 0


def login_whitelist_row_match(provider: str, login: str) -> bool:
    """行式新行命中：provider 精确 + username 大小写不敏感（LOWER 双侧）。"""
    return read_one_any("login_whitelist_row_match", (provider, login)) is not None


def login_whitelist_legacy_column(provider: str) -> str | None:
    """老列兜底的物理列名（`<provider>_username`）；provider 不合白名单 → None。

    本函数是该列名的**唯一**产生点：调用方只能传 provider key，不得自己拼列名。
    """
    key = provider or ""
    return f"{key}_username" if _LOGIN_WL_PROVIDER_RE.fullmatch(key) else None


def login_whitelist_legacy_column_match(provider: str, login: str) -> bool:
    """老列兜底命中（存量列式部署）。

    provider 不合标识符白名单 → False（等同该渠道无老数据）；
    物理列不存在（sqlite `no such column` / MySQL `unknown column`）→ False；
    其它 DB 异常**照原样上抛**，由调用方按原口径降级到文件白名单。
    """
    col = login_whitelist_legacy_column(provider)
    if not col:
        return False
    try:
        with _any_cursor() as c:
            c.execute(_LOGIN_WL_LEGACY_COLUMN_SQL.format(col=col), (login,))
            return c.fetchone() is not None
    except Exception as exc:  # noqa: BLE001 - 列缺失是正常分支，其余上抛
        msg = str(exc).lower()
        if "no such column" in msg or "unknown column" in msg:
            return False
        raise


# ---------- baseline 知识 upsert / 全局 ref（runtime project-info 的兜底写路径）----------
# 调用方（runtime/project_info/builder._write_to_obs）原本在自己进程主库上
# 读 id → UPDATE / INSERT → 取 lastrowid → 补 ref：三库拓扑下进程库没有这两张 mgmt 表，
# 整段落进外层 except（只留 OBS + 本地文件）。这里把「表 + 事务边界」一起收到 owner 域：
# 单次 upsert 是读后写，必须原子（`_any_tx`），否则两个并发刷新会各插一行。

def upsert_baseline_knowledge_any(repo_key: str, display_name: str, description: str,
                                  file_path: str, obs_key: str, content_hash: str) -> dict[str, Any]:
    """baseline 知识 upsert（任意拓扑），返回 {"action","id","changed"}。

    定位口径与 builder 原实现逐字一致：repo_key + scope='baseline' + name + archived=0；
    命中 → 按 id 刷新（保留原 id，已建 ref 不失效）；未命中 → 新建（id 取 lastrowid）。
    **不写 org_id / source_seq**：原 INSERT 也不写，这里不顺手补列（否则两侧数据不一致）。
    """
    with _any_tx() as c:
        c.execute(_any_sql("knowledge_baseline_id_any"), (repo_key, display_name))
        row = c.fetchone()
        if row:
            kid = int(row[0])
            c.execute(_any_sql("knowledge_baseline_refresh"),
                      (obs_key, content_hash, display_name, description, kid))
            return {"action": "updated", "id": kid,
                    "changed": int(getattr(c, "rowcount", 0) or 0)}
        c.execute(_any_sql("knowledge_baseline_insert_any"),
                  (repo_key, file_path, obs_key, content_hash, display_name, description))
        return {"action": "inserted", "id": int(getattr(c, "lastrowid", 0) or 0),
                "changed": 1}


def ensure_baseline_knowledge_ref_any(knowledge_id: int) -> int:
    """幂等建立 baseline 的全局场景关联（OR IGNORE），返回 1=新建 / 0=已存在或 id 非法。

    与原语句的常量口径一致：scene_id='' / agent_type='' / issue_num=0 / enabled=1 /
    created_by='system'（空串=全部场景、全部 Agent，0=不限 Issue）。
    id 非法（None / 0）时**不发 SQL**，直接返回 0 —— 原实现在 `if kid:` 处就短路了。
    """
    kid = int(knowledge_id or 0)
    if kid <= 0:
        return 0
    with _any_tx() as c:
        c.execute(_any_sql("knowledge_baseline_ref_ensure"), (kid,))
        return int(getattr(c, "rowcount", 0) or 0)


def baseline_knowledge_files_any(repo_key: str) -> list[tuple]:
    """基线知识（scope='baseline'）的 (file_path, obs_key)，按 id 倒序（任意拓扑）。

    与 `list_baseline_knowledge_files` 的区别：那条是 `%s` 方言、只有自有 DSN 拓扑可用，
    调用方必须自带本地兜底 SQL —— 兜底 SQL 正是 runtime/engine/service 的跨域表引用来源，
    而三库拓扑下 runtime 进程库没有 agent_shared_knowledge（视图 0 → 1146，被外层
    `except` 吞成「project-info 为空」）。这里两条拓扑同一份可移植语句。
    空 repo_key 不发 SQL 直接返回 []（与原查询的匹配结果等价）。
    """
    if not repo_key:
        return []
    return [tuple(r) for r in read_all_any("knowledge_baseline_files", (repo_key,))]


def has_manual_knowledge_ref(repo_key: str, agent_type: str = "", issue_num: int = 0,
                             scene_id: str = "") -> bool:
    """是否有关联到该（仓库/场景/agent/issue）的手工沉淀知识（source='manual'）。

    报 row 存在：scoped 列为空串或 0 视为通配（与 kernel 原 SQL 的
    `col = ? OR col = ''` 口径一致），只认 enabled=1 + accepted + 未归档。
    """
    row = read_one_any("knowledge_ref_manual_exists",
                       (scene_id, agent_type, issue_num, repo_key))
    return bool(row and row[0])


def list_agent_knowledge_refs(repo_key: str, agent_type: str = "", issue_num: int = 0,
                              scene_id: str = "") -> list[tuple]:
    """agent 沉淀知识关联行 (id, scope, source, obs_key, file_path, content_hash)。

    列序与 kernel 原查询逐字一致（调用方按下标解包）；去重口径 DISTINCT 保留。
    """
    return [tuple(r) for r in read_all_any(
        "knowledge_ref_agent_rows", (scene_id, agent_type, issue_num, repo_key))]


def repo_dev_scene(repo_key: str) -> str:
    """仓库默认场景 id（managed_repos.dev_scene）；无行/空值返回空串。"""
    row = read_one_any("repo_dev_scene", (repo_key,))
    return str(row[0] or "") if row else ""


# ---------- 渠道安装表的解绑/回显原语（runtime/routes/chat.py；任意拓扑） ----------
#
# 原实现在 chat.py 里用 `engine_wiring._connect(default_db_path())` 拿 runtime 库句柄直发
# 这三条 SQL：单库拓扑能跑，三库拆分后 runtime 库没有 grape_t_channel_installation（视图 0）
# → 1703 的持有者校验直接 1146（保存 IM 配置 500），另两条被 except 吞成「无引用 / 无安装」
# （app 释放误清他人映射、前端多渠表单恒「未接入」）。SQL 上移到本域后两条拓扑同源。

def installation_other_refs_any(app_id: str, owner_user_id: str) -> int:
    """该 app 的 active 安装里，除 (scope=user, owner 本人) 这条外还剩几条引用。"""
    if not app_id:
        return 0
    row = read_one_any("installation_other_refs_count", (app_id, str(owner_user_id)))
    return int(row[0] or 0) if row else 0


def installation_holders_any(app_id: str) -> list[tuple]:
    """该 app 的全部 active 持有行 (scope, owner_user_id)；无行返回空列表。"""
    if not app_id:
        return []
    return [tuple(r) for r in read_all_any("installation_holders_by_app", (app_id,))]


def installation_user_channel_rows_any(owner_user_id: str) -> list[tuple]:
    """某用户各渠道的安装行 (channel_type, status, config)，按 updated_at 倒序。

    口径照抄原查询：只认 active/disabled 两态（revoked 不参与回显），不做去重，
    「同渠道取最新一条」由调用方按首见保留（原实现同）。
    """
    return [tuple(r) for r in read_all_any("installation_user_channels", (str(owner_user_id),))]


def clear_user_mapping_feishu_any(app_id: str = "", user_id: str = "", updated_at: str = "") -> int:
    """清空飞书映射（app 释放按 app_id / 精确按 user_id），返回变更行数。

    与 `clear_user_mapping_feishu` 的区别：那条是 `%s` 方言、只在自有 DSN 拓扑可用，
    调用方因此保留了本地兜底 SQL（跨域统计来源）；本函数走 `?` 具名查询，两条拓扑同源。
    updated_at 由调用方算出传参（原实现用 Python 侧 `datetime.now().isoformat()`）。
    """
    if app_id:
        return exec_any("um_clear_feishu_by_app", (updated_at, app_id))
    if not user_id:
        raise ValueError("app_id / user_id 至少给一个")
    return exec_any("um_clear_feishu_by_user", (updated_at, str(user_id)))


def delete_feishu_onboard_task_any(app_id: str) -> int:
    """删除该 app 的飞书扫码接入任务（任意拓扑；空 app_id 不落到 `WHERE app_id=''`）。"""
    if not app_id:
        return 0
    return exec_any("onboard_task_delete_by_app", (app_id,))


# ---------- IM 身份解析 / 巡检执行卡（runtime/im/handler_async；任意拓扑） ----------
#
# 原实现在 runtime 进程里用进程主库游标直发这四条 SQL：单库拓扑能跑，三库拆分后
# 渠道安装 / 渠道身份 / 巡检任务 / 流水线场景四表只在 mgmt 库（视图 0）→ 1146 被内部
# except 吞成「查不到用户 / 无场景」，表现为钉钉等新引擎渠道消息 uid=0（名下没有仓库）、
# 巡检卡片的场景下拉恒空。身份反查的两表 JOIN 不跨域（同属本域），仍留一条具名查询。


def sender_identity_user_by_app_any(app_id: str, sender_id: str) -> str:
    """按 (app, 平台用户) 取发送者绑定用户 id（任意拓扑）；无行/参数空返回空串。"""
    if not app_id or not sender_id:
        return ""
    row = read_one_any("sender_identity_user_by_app", (app_id, str(sender_id)))
    return str(row[0]) if row else ""


def installation_owner_by_app_any(app_id: str) -> str:
    """按 app 取 user 轨安装的 owner_user_id（单用户 bot 兜底）；无行返回空串。"""
    if not app_id:
        return ""
    row = read_one_any("installation_owner_by_app_user_scope", (app_id,))
    return str(row[0]) if row else ""


def autopilot_task_brief_any(task_id) -> tuple | None:
    """取巡检任务的 (repo_key, name)（任意拓扑）；不存在返回 None。"""
    row = read_one_any("autopilot_task_brief_row", (int(task_id),))
    return tuple(row) if row else None


def autopilot_task_custom_fields_any(task_id) -> str | None:
    """按列名取巡检任务的 custom_fields（任意拓扑）；任务不存在返回 None。

    Issue #5456：供 runtime 字段级审计反查任务侧配置，避免按整行位置下标解析。
    """
    row = read_one_any("autopilot_task_custom_fields_row", (int(task_id),))
    return row[0] if row else None


def scene_names_by_repo_any(repo_key: str) -> list[tuple]:
    """仓库下在用场景的 (scene_id, name) 列表，按 name 排序；无行返回空列表。"""
    return [tuple(r) for r in read_all_any("scene_names_by_repo", (repo_key or "",))]


# ---------- 巡检任务调度（runtime/engine/scheduler.py；任意拓扑） ----------
#
# 任务表与订阅表都归本域。原实现四处读 + 一处写全是「mgmt_lib 优先 / 进程主库兜底 SQL」
# 双分支：兜底 SQL 正是跨域引用来源，而三库拓扑下 runtime 进程库没有 autopilot_* 表
# （视图 0 → 1146，被调度循环的 except 吞成「无任务 / 无订阅者 / 无 last_run」）。
# 现统一到任意拓扑原语：自有 DSN → 本域连接，单库 → 进程主库 + db_lock，SQL 只留本域一份。
# 订阅 + 任务的 JOIN 两表同属本域（不是跨域 JOIN），整条保留；列序与原语句逐字一致。


def autopilot_subscribers_any(task_id) -> list[tuple]:
    """任务订阅者 (user_id, name, repo_key)；无订阅返回空列表。"""
    return [tuple(r) for r in read_all_any("autopilot_subscribers_by_task", (int(task_id),))]


def list_enabled_autopilot_tasks_any() -> list[tuple]:
    """启用中的自动化任务全列（列序与调度器原查询逐字一致，调用方按下标解包）。"""
    return [tuple(r) for r in read_all_any("autopilot_tasks_enabled_full", ())]


def autopilot_task_row_any(task_id) -> tuple | None:
    """单条任务全列（列序与调度器触发路径原查询逐字一致）；不存在返回 None。"""
    row = read_one_any("autopilot_task_full_row", (int(task_id),))
    return tuple(row) if row else None


def autopilot_task_last_run_any(task_id) -> tuple | None:
    """任务最近运行时间行 (last_run_at,)；无行返回 None（调用方 `row[0] if row else ''`）。"""
    return read_one_any("autopilot_task_last_run", (int(task_id),))


def set_autopilot_run_info_any(task_id, last_run_at: str, next_run_at: str) -> int:
    """回写 last_run_at / next_run_at / updated_at（updated_at 与原实现一致 = last_run_at）。"""
    return exec_any("autopilot_run_info_set",
                    (last_run_at, next_run_at, last_run_at, int(task_id)))


def set_autopilot_dispatch_state_any(task_id, state: str, reason: str = "") -> int:
    """写任务的不可派发状态（状态 + 原因 + 进入时间），返回变更行数。

    Issue #3733：**返回值就是「状态是否真的变更」**——语句带 `AND dispatch_state<>?`
    谓词，库内已是目标状态时返回 0 行：

    - 并发多副本同时扫描到同一空指令任务时，只有一处 UPDATE 命中 → 只有那一处留痕，
      日志量不随副本数、tick 频率增长；
    - 调用方据此决定是否打 WARNING，跨重启也以库内状态为权威（进程内记忆只做节流）。

    `state` 取 `autopilot_state` 中的常量（`''` = 恢复正常可派发）。
    """
    _now = datetime.now(timezone.utc).isoformat()
    return exec_any("autopilot_dispatch_state_set",
                    (state or "", reason or "", _now, _now, int(task_id), state or ""))


def set_autopilot_failure_state_any(task_id, consecutive_failures, last_error_code,
                                    offline_since, backoff_until, circuit_paused,
                                    updated_at) -> int:
    """Issue #3800：任意拓扑写退避/熔断状态（与 lib 原语同语义、同一条 UPDATE）。"""
    return exec_any("autopilot_failure_state_set",
                    (updated_at, backoff_until or "", int(consecutive_failures or 0),
                     last_error_code or "", offline_since or "", backoff_until or "",
                     1 if circuit_paused else 0, updated_at, int(task_id)))


def clear_autopilot_failure_state_any(task_id, next_run_at, updated_at) -> int:
    """Issue #3800：任意拓扑清空退避/熔断状态（引擎恢复自愈）。"""
    return exec_any("autopilot_failure_state_clear",
                    (next_run_at or "", updated_at, int(task_id)))


# ---------- 仓库级 bot token / 登录名（kernel/token_resolver；任意拓扑） ----------
#
# 第 2 级策略（RepoBotToken）的四处读写 + 回帖链的 actor 归属判定。原实现全部在
# kernel 里用进程主库游标直发 SQL：单库拓扑能跑，三库拓扑下 managed_repos 只在 mgmt
# 库 → 1146（被内部 except 吞成「无凭据」，策略链静默降级到全局 bot 或用户 token），
# 同表副本存在时则按副本判定（过期标记/登录名与实际不一致）。列序与谓词照抄原语句。


def repo_bot_token_from_legacy_column_any(repo_key: str, column: str) -> str:
    """读 managed_repos 的 legacy bot token 列（密文原值）；列名走本域白名单。

    返回原值（未解密）——解密在调用方（credential_crypto 属 mgmt auth，由调用方函数内
    导入，读侧密钥口径不变）。空行/空值返回空串。未登记列抛 KeyError。
    """
    name = _REPO_TOKEN_COLUMN_QUERIES.get(column)
    if name is None:
        raise KeyError(f"unsupported managed_repos token column: {column}")
    row = read_one_any(name, (repo_key,))
    return str(row[0]) if row and row[0] else ""


def repo_bot_token_status_any(repo_key: str) -> str:
    """仓库级 bot token 状态列（bot_token_status）；无行/空值返回空串。

    调用方原口径是「行存在且值 == 'expired'」，空串与无行等价（都不会短路执行链）。
    """
    row = read_one_any("repo_bot_token_status", (repo_key,))
    return str(row[0] or "") if row else ""


def set_repo_bot_token_status_any(repo_key: str, status: str) -> int:
    """置仓库级 bot token 状态（'expired' 或 ''），返回影响行数。

    原实现是两条字面量语句（mark_expired / clear_expired），此处合并成一条参数化
    UPDATE：唯一可变的是状态值，谓词与 rowcount 语义（仓库不存在 → 0）不变。
    """
    return exec_any("repo_bot_token_status_set", (status or "", repo_key))


# ---------- Issue #6677：凭据级健康（上游 401/403 回流） ----------
#
# 401/403 是「这份推送凭据还能不能用」的唯一权威证据，按凭据维度落唯一状态，
# 再投影到该凭据名下的托管仓。写侧由 runtime 的真实使用失败/成功触发；读侧只读库，
# 不做任何上游探测（列表接口零新增外部调用）。

def get_credential_health_any(user_id: Any, provider: str, kind: str = "pat") -> Any | None:
    """读凭据健康行 ``(health, health_reason, checked_at)``；无行返回 None。

    空 health 串与无行同义：未知，调用方不得据此判 ``valid``。
    """
    uid = "" if user_id is None else str(user_id)
    return read_one_any("user_credential_health_get", (uid, provider or "", kind or "pat"))


def set_credential_health_any(user_id: Any, provider: str, kind: str,
                              health: str, reason: str = "",
                              checked_at: str = "") -> int:
    """写凭据健康状态，返回影响行数（凭据不存在 → 0）。"""
    uid = "" if user_id is None else str(user_id)
    return exec_any("user_credential_health_set",
                    (health or "", reason or "", checked_at or "",
                     uid, provider or "", kind or "pat"))


def repo_credential_target_any(repo_key: str) -> Any | None:
    """读仓库推送凭据归属 ``(host_user_id, bot_token_status)``；未托管返回 None。"""
    return read_one_any("managed_repo_credential_target", (repo_key or "",))


def repo_credential_targets_map(repo_keys) -> dict:
    """批量读仓库推送凭据归属 ``{repo_key: (host_user_id, bot_token_status)}``。

    与 ``repo_credential_target_any`` 同表同列同口径，按分块一次 ``IN`` 取回；
    列表页凭据健康投影用它替代逐仓查询（N 仓从 N 次查库降到 ⌈N/400⌉ 次）。
    未托管仓库不在返回字典里。
    """
    keys = list(dict.fromkeys(str(k) for k in (repo_keys or []) if k))
    if not keys:
        return {}
    out: dict = {}
    for start in range(0, len(keys), _REPO_KEY_QUERY_CHUNK):
        chunk = keys[start:start + _REPO_KEY_QUERY_CHUNK]
        ph = ",".join(["?"] * len(chunk))
        with _any_cursor() as c:
            rows = c.execute(
                "SELECT repo_key, COALESCE(host_user_id,''), COALESCE(bot_token_status,'') "
                f"FROM managed_repos WHERE repo_key IN ({ph})", tuple(chunk),
            ).fetchall() or []
        for r in rows:
            out[str(r[0])] = (str(r[1] or ""), str(r[2] or ""))
    return out


def record_repo_credential_failure_any(repo_key: str, http_status, reason: str = "") -> Any | None:
    """上游 401/403 使用失败回流（任意拓扑）。429/5xx/超时返回 None 不改状态。"""
    from src.domains.mgmt.user.credential_health import record_repo_use_failure
    return record_repo_use_failure(repo_key, http_status, reason)


def record_repo_credential_success_any(repo_key: str) -> Any | None:
    """上游使用成功自愈：清除该凭据失效状态并同步名下托管仓。"""
    from src.domains.mgmt.user.credential_health import record_repo_use_success
    return record_repo_use_success(repo_key)


def push_credential_health_any(repo_key: str) -> dict:
    """读仓库推送凭据健康投影（零上游调用）。"""
    from src.domains.mgmt.user.credential_health import push_credential_health_for_repo
    return push_credential_health_for_repo(repo_key)


def stored_access_token_any(grape_user_id: Any, provider: str) -> str:
    """external_identities 的 access_token 密文原值（status IN (1, 4)）。

    供 token_resolver.read_stored_token 使用：不触发 OAuth 刷新、只读一列，
    解密与过期判定都留在调用方（口径不变）。
    """
    row = read_one_any("ei_stored_access_token", (str(grape_user_id), provider or ""))
    return str(row[0]) if row and row[0] else ""


def oauth_token_status_any(grape_user_id: Any, provider: str) -> tuple | None:
    """external_identities 的 (access_token, status) 原值（status IN (1, 4)）。

    只交出密文与状态列，解密与「过期仍返回 token」的口径留在调用方（逐字照抄原语句，
    无 LIMIT：原实现 fetchone 取首行，与 LIMIT 1 不同行序多行的取舍保持一致）。
    """
    return read_one_any("ei_oauth_token_status", (str(grape_user_id), provider or ""))


def token_expires_at_any(grape_user_id: Any, provider: str) -> Any | None:
    """external_identities.token_expires_at 原值（status IN (1, 4)）；无行返回 None。

    时间字符串的解析（UTC 口径 / 解析失败=0）留在调用方，本域不做时间语义判定。
    """
    row = read_one_any("ei_token_expires_at", (str(grape_user_id), provider or ""))
    return row[0] if row else None


def mark_external_identity_expired_any(grape_user_id: Any, provider: str) -> int:
    """凭据失效标记（任意拓扑）：external_identities.status 1 → 4，返回影响行数。

    与同模块 `mark_external_identity_expired`（`db_registry.cursor("mgmt")` + `%s`，
    供 outbox drain / mgmt 进程用）语义逐字一致，区别只在拓扑：自有 DSN 走 mgmt 连接，
    单库/测试拓扑回落进程主库，所以 runtime 侧不必再留一份本地兜底语句。

    只改 status=1 的行（已是 4 的行不改，重复标记 rowcount=0）；不做「凭据是否真失效」
    的判定，那是调用方 401/invalid_grant 口径。
    """
    uid = "" if grape_user_id is None else str(grape_user_id)
    return exec_any("ei_expire_mark", (uid, provider or ""))


# ---------- 事件知识清理 / 账户名（runtime/routes/events.py 调用；任意拓扑） ----------
#
# 原实现每个站点都是「mgmt_lib 优先 + 本地兜底 SQL」：兜底只在单库/视图期执行，
# 却是跨域表引用的来源，且自有 DSN 拓扑下进程库没有该表（无视图 → 1146）。
# 兜底侧上移成 owner 域原语后，两条拓扑同一份语句；调用方不再保留任何外域 SQL。
# 删除顺序与原实现一致（先按 knowledge_id 删 ref，再删主表），并在同一事务里完成。


#: scene_knowledge_ref 的 IN 列表分块大小（MySQL/sqlite 参数上限的保守值）。
_KNOWLEDGE_REF_DELETE_CHUNK = 400


def knowledge_obs_keys_scoped(repo_key: str, scope: str, agent_type: str,
                              issue_num: Any) -> list[str]:
    """按（仓库/scope/agent/issue）取非空 obs_key（事件清理删对象用）。

    issue_num 按调用方原值绑定（原 SQL 就是这么绑的；gitee 的 issue 号可能是非数字串，
    这里不强制 int，避免把可跑的站点点成 500）。
    """
    rows = read_all_any("knowledge_obs_keys_scoped", (repo_key, scope, agent_type, issue_num))
    return [str(r[0]) for r in rows if r and r[0]]


def knowledge_ids_scoped(repo_key: str, scope: str, agent_type: str,
                         issue_num: Any) -> list[int]:
    """按（仓库/scope/agent/issue）取知识主键 id 列表（任意拓扑）；issue_num 原值绑定。"""
    rows = read_all_any("knowledge_ids_scoped_portable", (repo_key, scope, agent_type, issue_num))
    return [int(r[0]) for r in rows if r and r[0] is not None]


def delete_event_knowledge_any(repo_key: str, scope: str, agent_type: str,
                               issue_num: Any) -> dict[str, int]:
    """删除某事件的知识记录（任意拓扑，单事务）：先删 ref 再删主表。

    与 `delete_event_knowledge`（自有 DSN / MySQL 方言）同语义，供单库与
    自有 DSN 两条拓扑共用；返回口径一致（knowledge / refs_deleted / rows_deleted）。
    issue_num 按原值绑定（不强制 int，gitee 的 issue 号可能是非数字串）。
    """
    params = (repo_key, scope, agent_type, issue_num)
    refs_deleted = 0
    with _any_tx() as c:
        c.execute(_any_sql("knowledge_ids_scoped_portable"), params)
        kids = [int(r[0]) for r in (c.fetchall() or []) if r and r[0] is not None]
        for start in range(0, len(kids), _KNOWLEDGE_REF_DELETE_CHUNK):
            chunk = kids[start:start + _KNOWLEDGE_REF_DELETE_CHUNK]
            ph = ",".join(["?"] * len(chunk))
            cur = c.execute(
                f"DELETE FROM scene_knowledge_ref WHERE knowledge_id IN ({ph})",
                tuple(chunk))
            refs_deleted += int(getattr(cur, "rowcount", 0) or 0)
        cur = c.execute(_any_sql("knowledge_delete_scoped"), params)
        rows_deleted = int(getattr(cur, "rowcount", 0) or 0)
    return {"knowledge": len(kids), "refs_deleted": refs_deleted,
            "rows_deleted": rows_deleted}


def account_username_by_id_any(account_id: Any) -> str:
    """按账户 id 取 username（任意拓扑）；id 为空/账户不存在返回空串。

    供外域把 `owner_name = (SELECT username FROM grape_accounts WHERE id=?)`
    这类跨域子查询拆成「本域取标量 + 参数化比对」（原 SQL 子查询为空时恒不匹配，
    这里同样以空串表示「无此账户」，由调用方决定是否生成该过滤分支）。
    """
    if not account_id:
        return ""
    row = read_one_any("account_username_by_id", (str(account_id),))
    return str(row[0] or "") if row else ""


def user_account_username_by_id_any(user_id: Any) -> str:
    """按 id 取账号用户名（任意拓扑，读 grape_accounts）；无行 / id 非法 → 空串。

    历史实现读的是已清退的 `user_accounts`（现网 0 行），永远返回空；
    2026-11-22 起统一读权威账号表 grape_accounts；函数名保留以免改调用点。

    `id` 非法（0 / 非数字）→ 空串且**不查库**：原调用点（runtime/pipeline/account_env
    的 autopilot 任务创建者解析）在 `created_by=0` 的历史任务上正是这么短路的 —— 一次
    无意义查询换不来任何信息。id 按整数绑定：两边后端的该列都是 INTEGER 主键，
    传字符串在 MySQL 侧会走隐式转换、在 SQLite 侧直接匹配不到。

    没有 is_disabled / is_active 过滤：恢复的是原语句逐字口径（已停用账号也要回原名，
    是否采用由调用方的账号形态校验决定）。
    """
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        return ""
    if not uid:
        return ""
    row = read_one_any("user_account_username_by_id", (uid,))
    return str(row[0] or "") if row else ""


def account_id_by_username_valid_any(username: str, cursor: Any = None) -> Any | None:
    """用户名 → 有效账号 id（任意拓扑，大小写不敏感）；无此账号返回 None。

    `valid` 口径：id 非空且不是历史 int 主键的 `'0'` 哨兵 —— 原 `grape_accounts_0b3fdc`
    兜底 SQL 的同一过滤（供「引擎 owner_name 是否真的指向某个用户」的判定使用）。
    `cursor` 非空且单库/测试拓扑 → 复用调用方游标（不嵌套 db_lock、保住调用方事务快照）；
    自有 DSN → 忽略它，走 mgmt 连接（那正是原来 1146 的来源）。
    """
    if not username:
        return None
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("account_id_by_username_valid"), (username,))
        row = c.fetchone()
    return row[0] if row else None


def account_id_by_username_ci_any(username: str, cursor: Any = None) -> Any | None:
    """用户名 → 账号 id（任意拓扑，LOWER 双侧）；无此账号返回 None。

    逐字照抄原 `grape_accounts_d0ac07`：不加 LIMIT、不过滤 id 哨兵（用户名理论上唯一，
    首行即答案；收紧会改变 claim_by_tag 的 user scope 过滤结果）。`cursor` 语义同上。
    """
    if not username:
        return None
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("account_id_by_username_ci"), (username,))
        row = c.fetchone()
    return row[0] if row else None


def account_id_by_username_first_any(username: str, cursor: Any = None) -> str | None:
    """用户名 → 账号 id（任意拓扑，LOWER 双侧 + `LIMIT 1`）；无此账号返回 ``None``。

    逐字照抄 runtime 注册回填的兜底句 `SELECT id FROM grape_accounts WHERE
    LOWER(username)=LOWER(?) LIMIT 1`（`routes/runtime.py` 的 D32 补丁：user scope
    凭据注册时把 `owner_id` 对齐到 `grape_accounts.id`）。原实现是「mgmt lib →
    foreign-only lib → 进程主库直发」三段兜底，后两段在三库拓扑下必 1146（进程库
    没有该表、视图 0），整段被外层 `except` 吞成「owner_id 保持凭据行原值」——
    个人引擎的 scope 判定因此按错 owner 落库。上移后两条拓扑跑同一份语句。

    与 `account_id_by_username_ci_any` 的区别只有 `LIMIT 1`（原语句自带，别合）。
    返回口径按 `get_account_id_by_username`（lib 侧主路径）：**id 为空/`None` 视为
    未命中**返回 ``None``，由调用方决定回退值（不把空串当账号写进 owner_id）。
    `cursor` 语义同 `account_id_by_username_ci_any`：单库 / 测试拓扑复用它（调用方
    库即本域库），自有 DSN 忽略、走 mgmt 连接。
    """
    if not username:
        return None
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("account_id_by_username_ci_limit1"), (username,))
        row = c.fetchone()
    if not row or row[0] in (None, ""):
        return None
    return str(row[0])


# ---------- 代发内容台账（kernel/outbound_ledger 调用；任意拓扑） ----------
#
# outbound_content_ledger 归 mgmt。kernel 原实现「建表 + 6 条读写语句」全打在进程主库上：
# 单库拓扑能跑；三库拓扑下进程库里没有该表（视图 0）→ 1146，写侧被 except 吞成 False
# （记账只剩进程内 TTL 集合，多进程/重启/超过 300s 的回声全部漏拦），读侧被吞成「放行」
# （用户消息被误当自己的回声拦掉的概率反而没了，但防线也等于不存在），
# 且同表副本存在时静默读写副本。现按「表归谁、SQL 归谁」把结构与读写全部下沉本域：
# kernel 只留行为（TTL 集合、指纹、时效窗口、放行策略），一条 SQL 都不剩。
#
# 方言：`?` 占位符、`INSERT OR IGNORE`（MySQL 桥翻译为 INSERT IGNORE）、
# `datetime('now')` 一律不用——截止时间由调用方在 Python 侧算成 '%Y-%m-%d %H:%M:%S' 传参。

OUTBOUND_LEDGER_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS outbound_content_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        provider TEXT DEFAULT '',
        repo_key TEXT DEFAULT '',
        content_type TEXT DEFAULT '',
        content_id TEXT DEFAULT '',
        issue_number TEXT DEFAULT '',
        actor_identity TEXT DEFAULT '',
        origin_channel TEXT DEFAULT 'webhook',
        origin_task TEXT DEFAULT '',
        content_hash TEXT DEFAULT '',
        created_at TEXT DEFAULT ''
    )
"""


def outbound_ledger_ddl() -> str:
    """outbound_content_ledger 建表 DDL（只读快照，供文档/测试比对）。"""
    return OUTBOUND_LEDGER_TABLE_SQL


def ensure_outbound_ledger_table() -> None:
    """幂等引导 outbound_content_ledger（建表 + 两个索引 + 旧索引列数迁移）。

    步骤与容错口径与 kernel 原 `_ensure_table` 逐条等价：
      1) CREATE TABLE IF NOT EXISTS（失败抛出——建表失败说明连接/权限有问题，与原实现一致）；
      2) 唯一索引 (provider, repo_key, content_type, content_id)：漏建会让
         INSERT OR IGNORE 失去去重语义（重复记账 → 幻觉命中），故失败只告警不阻断；
      3) 旧 3 列唯一索引迁移：该索引不含 repo_key，同 ID 跨仓会被误判重复。
         列数探测用 information_schema（MySQL 专有）：sqlite / 无该目录时探测失败即跳过，
         `CREATE ... IF NOT EXISTS` 已覆盖新库，行为与原实现一致；
      4) 指纹索引 (provider, content_hash)：读侧旁路核对用。

    连接按拓扑自适应（自有 DSN → mgmt；单库 → 进程主库并持 db_lock、末尾提交）。
    本函数自身不做「一次性」缓存：调用方（kernel）按连接对象缓存，避免热路径重复往返。
    """
    with _any_cursor(write=True) as c:
        c.execute(OUTBOUND_LEDGER_TABLE_SQL)
        try:
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_outbound_ledger_cid "
                      "ON outbound_content_ledger (provider, repo_key, content_type, content_id)")
        except Exception as exc:  # noqa: BLE001 - 索引已存在/方言差异不阻断记账
            log.debug(f"outbound ledger unique index skipped: {exc}")
        try:
            c.execute("SELECT COUNT(DISTINCT COLUMN_NAME) FROM information_schema.statistics "
                      "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='outbound_content_ledger' "
                      "AND INDEX_NAME='idx_outbound_ledger_cid'")
            _row = c.fetchone()
            _ncols = int(_row[0]) if _row and _row[0] is not None else 0
            if _ncols and _ncols < 4:
                c.execute("DROP INDEX idx_outbound_ledger_cid ON outbound_content_ledger")
                c.execute("CREATE UNIQUE INDEX idx_outbound_ledger_cid "
                          "ON outbound_content_ledger "
                          "(provider, repo_key, content_type, content_id)")
        except Exception as exc:  # noqa: BLE001 - sqlite/无 information_schema：跳过迁移
            log.debug(f"outbound ledger index migration skipped: {exc}")
        try:
            c.execute("CREATE INDEX IF NOT EXISTS idx_outbound_ledger_hash "
                      "ON outbound_content_ledger (provider, content_hash)")
        except Exception as exc:  # noqa: BLE001 - 索引已存在不阻断记账
            log.debug(f"outbound ledger hash index skipped: {exc}")


def record_outbound_ledger(provider: str, repo_key: str, content_type: str, content_id: str,
                           issue_number: str = "", actor_identity: str = "",
                           origin_channel: str = "webhook", origin_task: str = "",
                           content_hash: str = "", created_at: str = "") -> None:
    """记一条代发台账（INSERT OR IGNORE：同键重复记账静默丢弃，幂等）。

    只落库，不判断入账前提（provider/repo/type/content_id 非空与 TTL 集合都在调用方，
    口径不变）。created_at 由调用方给（调用方原语义就是 Python 侧 time.strftime）。
    失败向上抛——调用方的 best-effort 包装负责降级，避免本层静默吞异常。
    """
    exec_any("outbound_ledger_insert",
             (provider, repo_key, content_type, content_id, issue_number, actor_identity,
              origin_channel, origin_task, content_hash, created_at))


# ── 插件安装注册表（mgmt 归属）──────────────────────────────────────────────
def plugin_registry_readable() -> bool:
    """安装注册表可读性探针：能查询即 True（空表也算可读）。

    读不到（表缺失 / 连接不可用）时**原样抛异常**——调用方（runtime 的插件状态
    判定）据此区分「已装事实未知」与「确实未装载」，不得把不可读当成未装载。
    """
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT 1 FROM grape_t_plugin_registry LIMIT 1")
        c.fetchone()
    return True


# ── 沙箱 provider / template 注册（worker 上报链）────────────────────────────
# 这些表归 mgmt（管理面配置，多租户共享）。runtime 侧的 worker 上报只调下面这些
# 原语，不再自己写 SQL；编排（加密、引擎白名单校验）仍留在 runtime。
def sandbox_provider_by_id(provider_id: str) -> dict:
    """Provider 行（同域契约读口；通用层不得直接拼 SQL）。

    返回 {provider_id, platform, endpoint, api_key_present,
          runtime_credential_id, validation_status, enabled}；不存在 -> {}。
    """
    pid = str(provider_id or "").strip()
    if not pid:
        return {}
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT id, platform, endpoint, api_key_enc, runtime_credential_id, "
                  "validation_status, enabled FROM grape_t_sandbox_provider_config "
                  "WHERE id=?", (pid,))
        row = c.fetchone()
    if not row:
        return {}
    return {"provider_id": str(row[0]), "platform": str(row[1] or ""),
            "endpoint": str(row[2] or ""),
            "api_key_present": bool(str(row[3] or "").strip()),
            "runtime_credential_id": int(row[4] or 0),
            "validation_status": str(row[5] or ""),
            "enabled": int(row[6] or 0)}


def sandbox_provider_by_credential(credential_id: int) -> tuple:
    """按 credential 取 (id, api_key_enc, extra_config)；无行返回 ()。

    优先 provider_workers mapping（一个 Provider 多 Worker）；
    旧库/旧 Provider 回退 runtime_credential_id 一对一列。
    """
    with db_registry.cursor_for("mgmt") as c:
        try:
            c.execute("SELECT provider_id FROM grape_t_sandbox_provider_workers "
                      "WHERE credential_id=? LIMIT 1", (credential_id,))
            _m = c.fetchone()
        except Exception:
            _m = None
        _pid = str(_m[0]) if _m else ""
        if _pid:
            c.execute("SELECT id, api_key_enc, extra_config FROM grape_t_sandbox_provider_config "
                      "WHERE id=?", (_pid,))
        else:
            c.execute("SELECT id, api_key_enc, extra_config FROM grape_t_sandbox_provider_config "
                      "WHERE runtime_credential_id=?", (credential_id,))
        row = c.fetchone()
        return tuple(row) if row else ()


def sandbox_provider_ids_by_credential(credential_id: int) -> list[str]:
    """该凭据关联的 provider id 列表（吊销前的在制动静检查用）。"""
    with db_registry.cursor_for("mgmt") as c:
        try:
            c.execute("SELECT provider_id FROM grape_t_sandbox_provider_workers "
                      "WHERE credential_id=?", (credential_id,))
            ids = [str(r[0]) for r in c.fetchall()]
        except Exception:
            ids = []
        c.execute("SELECT id FROM grape_t_sandbox_provider_config WHERE runtime_credential_id=?",
                  (credential_id,))
        for r in c.fetchall():
            if str(r[0]) not in ids:
                ids.append(str(r[0]))
        return ids


def sandbox_provider_ids_all() -> list[str]:
    """全部 Provider id（含 disabled）：周期对账 / 探针清理按库内全量扫描。

    原调用点（``src/api/server_tasks.py`` 的模板对账与 probe 清理循环）在 db_lock
    下直查 mgmt 表；改经本原语后只见 provider id 列表，连接路由由
    ``cursor_for("mgmt")`` 单一决定（三库拓扑缺 DSN 时显式失败，不静默串库）。
    """
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT id FROM grape_t_sandbox_provider_config")
        return [str(r[0]) for r in (c.fetchall() or []) if r[0]]


def sandbox_provider_owner_context(provider_id: str) -> dict:
    """Provider ownership anchors for authorization: primary credential + creator.

    `runtime_credential_id` is the primary credential (0 for legacy/system
    providers); `updated_by` is the creator/owner name fallback used only for
    those legacy rows. ``{}`` when the provider does not exist (callers must
    fail closed).
    """
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT runtime_credential_id, updated_by FROM "
                  "grape_t_sandbox_provider_config WHERE id=?", (str(provider_id),))
        row = c.fetchone()
    if not row:
        return {}
    try:
        _rid = int(row[0] or 0)
    except (TypeError, ValueError):
        _rid = 0
    return {"runtime_credential_id": _rid, "updated_by": str(row[1] or "")}


def sandbox_provider_owner_contexts(provider_ids) -> dict:
    """Batch form of `sandbox_provider_owner_context` (one query per page)."""
    _ids = [str(x) for x in (provider_ids or []) if x]
    if not _ids:
        return {}
    _ph = ",".join("?" * len(_ids))
    with db_registry.cursor_for("mgmt") as c:
        c.execute(f"SELECT id, runtime_credential_id, updated_by FROM "
                  f"grape_t_sandbox_provider_config WHERE id IN ({_ph})", tuple(_ids))
        rows = c.fetchall()
    out: dict = {}
    for row in rows:
        try:
            _rid = int(row[1] or 0)
        except (TypeError, ValueError):
            _rid = 0
        out[str(row[0])] = {"runtime_credential_id": _rid,
                            "updated_by": str(row[2] or "")}
    return out


def sandbox_providers_by_credential(credential_id: int) -> list[tuple]:
    """(id, platform, endpoint, api_key_enc, extra_config, max_sandboxes) —— enabled 的 provider 行。

    mapping 优先；旧 runtime_credential_id 回退，保证存量 Worker 不受影响。
    """
    with db_registry.cursor_for("mgmt") as c:
        try:
            c.execute(
                "SELECT id, platform, endpoint, api_key_enc, extra_config, max_sandboxes "
                "FROM grape_t_sandbox_provider_config "
                "WHERE (enabled=1 OR COALESCE(validation_status,'')='pending') "
                "AND (runtime_credential_id=? OR id IN "
                "(SELECT provider_id FROM grape_t_sandbox_provider_workers WHERE credential_id=?))",
                (credential_id, credential_id))
        except Exception:
            c.execute("SELECT id, platform, endpoint, api_key_enc, extra_config, max_sandboxes "
                      "FROM grape_t_sandbox_provider_config "
                      "WHERE (enabled=1 OR COALESCE(validation_status,'')='pending') "
                      "AND runtime_credential_id=?", (credential_id,))
        return [tuple(r) for r in c.fetchall()]


def usernames_by_ids(user_ids) -> dict:
    """{user_id: username} —— 沙箱列表把 created_by 还原成 owner 名（原 LEFT JOIN user_accounts）。

    grape_accounts.id 是 VARCHAR（UUID），不能 int() 强转——历史实现对 UUID owner
    抛 ValueError，导致 /api/runtime/cloud-sandboxes 整页 500（实测）。键按原值
    str 归一，兼容历史整数 id 行。
    """
    keys = [str(x) for x in (user_ids or []) if str(x or "").strip()]
    if not keys:
        return {}
    ph = ",".join(["%s"] * len(keys))
    with db_registry.cursor_for("mgmt") as c:
        c.execute(f"SELECT id, username FROM grape_accounts WHERE id IN ({ph})", tuple(keys))
        return {str(r[0]): (r[1] or "") for r in c.fetchall()}


def nicknames_by_usernames(usernames) -> dict:
    """批量按账号名（大小写不敏感）取昵称 {username_lower: nickname}。

    需求中心列表/详情展示人员昵称时一次批量查，避免逐行 N+1。账号不存在或昵称
    为空串时该键缺省，调用方自行回退账号名。
    """
    keys = sorted({str(u).strip().lower() for u in (usernames or []) if str(u).strip()})
    if not keys:
        return {}
    # username_lower 生成列只在 MySQL 存在（SQLite 是 LOWER(username) 表达式索引、无此列）。
    # MySQL 下 WHERE LOWER(username) 用不上索引会整表扫，故优先查生成列；未命中（历史行
    # 未回填）或该列不可用时回退函数匹配，口径同 get_account_id_by_username。
    from src.kernel import db_registry
    from src.kernel.session_manager import _is_mysql_backend
    _use_lower_col = db_registry.uses_own_dsn("mgmt") or _is_mysql_backend()
    out: dict = {}
    from src.kernel.bulk_read import reader as _reader
    with _reader("mgmt") as c:
        if _use_lower_col:
            ph = ",".join(["?"] * len(keys))
            c.execute(f"SELECT username_lower, nickname FROM grape_accounts "
                      f"WHERE username_lower IN ({ph})", tuple(keys))
            for r in (c.fetchall() or []):
                out[r[0]] = r[1] or ""
            missing = [k for k in keys if k not in out]
        else:
            missing = list(keys)
        if missing:
            ph2 = ",".join(["?"] * len(missing))
            c.execute(f"SELECT LOWER(username), nickname FROM grape_accounts "
                      f"WHERE LOWER(username) IN ({ph2})", tuple(missing))
            for r in (c.fetchall() or []):
                out.setdefault(r[0], r[1] or "")
    return out


def sandbox_provider_credential_ids(provider_ids) -> dict:
    """{provider_id: runtime_credential_id} —— 原 LEFT JOIN grape_t_sandbox_provider_config。"""
    keys = [str(x) for x in (provider_ids or []) if x]
    if not keys:
        return {}
    ph = ",".join(["%s"] * len(keys))
    with db_registry.cursor_for("mgmt") as c:
        c.execute(f"SELECT id, runtime_credential_id FROM grape_t_sandbox_provider_config "
                  f"WHERE id IN ({ph})", tuple(keys))
        return {r[0]: (r[1] or 0) for r in c.fetchall()}


def sandbox_providers_all() -> list[tuple]:
    """(id, platform, max_sandboxes) —— 全部启用 Provider（看板展示 active/max）。"""
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT id, platform, max_sandboxes FROM grape_t_sandbox_provider_config "
                  "WHERE enabled=1")
        return [tuple(r) for r in c.fetchall()]


def sandbox_provider_id_by_platform(platform: str) -> str:
    """平台唯一启用 Provider 的 id；无或同类多个返回空串（歧义不猜）。

    只用于台账缺失 provider_id 的历史行归属解析：平台名相同（如 ``devbox-demo``）
    但配置了多个接入实例时无法确定是哪一个，调用方须保留缺失并留痕。
    """
    name = str(platform or "").strip()
    if not name:
        return ""
    matched = [row for row in sandbox_providers_all()
               if str(row[1] or "").strip() == name]
    return str(matched[0][0]) if len(matched) == 1 else ""


def sandbox_provider_platform(provider_id: str) -> str:
    """provider 的 platform 键（沙箱杀灭时用来查后端工厂）。"""
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT platform FROM grape_t_sandbox_provider_config WHERE id=%s", (provider_id,))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def sandbox_provider_uid(provider_id: str) -> str:
    """provider 的终身稳定键 provider_uid（Issue #5432 生命周期事件跨库对账用）。

    入参是行内 provider_id（A12 主键），只作本行锚定；返回 provider_uid
    （UUIDv4 创建时一次性生成、终身不变）。旧库缺 provider_uid 列时回退空串——
    调用侧按空 uid 落库，不阻断事件采集。
    """
    with db_registry.cursor_for("mgmt") as c:
        try:
            c.execute("SELECT provider_uid FROM grape_t_sandbox_provider_config "
                      "WHERE id=%s", (provider_id,))
        except Exception as e:  # noqa: BLE001 - 迁移前旧库缺列，回退空 uid
            _msg = str(e).lower()
            if "unknown column" in _msg or "no such column" in _msg:
                return ""
            log.warning(f"sandbox_provider_uid lookup failed for provider_id={provider_id}: {e}")
            return ""
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def sandbox_provider_credential_id(provider_id: str) -> int:
    """provider 关联的 runtime_credential_id（0 = 未关联）。

    LLM 凭据路由要按 provider 的凭据 scope 决定走仓库级还是用户级凭据。
    """
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT runtime_credential_id FROM grape_t_sandbox_provider_config WHERE id=%s",
                  (provider_id,))
        row = c.fetchone()
        return int((row or [0])[0] or 0)


def sandbox_provider_endpoint(provider_id: str) -> str:
    """provider 当前 endpoint（空值不覆盖语义要用它）。"""
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT endpoint FROM grape_t_sandbox_provider_config WHERE id=?", (provider_id,))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def sandbox_provider_kill_config(provider_id: str) -> dict:
    """provider 的解密 kill 配置（对账 sweeper 杀僵尸箱用）。

    返回 ``{platform, endpoint, api_key, extra_config, provider_id, max_sandboxes,
    config_errors}``；provider 不存在返回 ``{}``。api_key 在此解密为明文（与
    ``runtime_provider_configs`` 同口径），仅进程内使用，不落日志/评论。api_key 解密失败
    或 extra_config 解析失败按空值降级（kill 可能仍可用），失败类型进 ``config_errors``
    交给 sweeper 记进槽位泄漏归因——此处同时告警，降级不再静默。
    """
    import json as _json

    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT platform, endpoint, api_key_enc, extra_config, id, max_sandboxes "
                  "FROM grape_t_sandbox_provider_config WHERE id=%s", (provider_id,))
        row = c.fetchone()
    if not row:
        return {}
    platform, endpoint, api_key_enc, extra_json, pid, max_sandboxes = row
    config_errors: list[str] = []
    api_key = ""
    if api_key_enc:
        try:
            from src.kernel.crypto import decrypt
            api_key = decrypt(api_key_enc)
        except Exception as _de:  # noqa: BLE001 - 解密失败按空 key（kill 可能仍可用）
            api_key = ""
            config_errors.append("api_key_decrypt_failed")
            log.warning(f"sandbox_provider_kill_config: decrypt api_key failed for "
                        f"provider_id={provider_id}: {type(_de).__name__}")
    try:
        extra = _json.loads(extra_json) if extra_json else {}
    except Exception as _je:  # noqa: BLE001
        extra = {}
        config_errors.append("extra_config_parse_failed")
        log.warning(f"sandbox_provider_kill_config: parse extra_config failed for "
                    f"provider_id={provider_id}: {type(_je).__name__}")
    return {"platform": str(platform or ""), "endpoint": str(endpoint or ""),
            "api_key": api_key, "extra_config": extra if isinstance(extra, dict) else {},
            "provider_id": str(pid or provider_id),
            "max_sandboxes": max_sandboxes,
            "config_errors": config_errors}


def update_sandbox_provider(provider_id: str, endpoint: str, api_key_enc: str,
                            extra_config: str, updated_by: str) -> int:
    """更新 Provider 接入配置（runtime worker 重报同用）。

    [旧 valid 失效] DevBox 的 api_key/endpoint 实际变更后，旧校验结论不再成立：
    同一次调用里重置 ``validation_status='pending'`` 并幂等入队 ``validate_cred``
    （见 :func:`requeue_provider_validation`）。非 DevBox 平台行为不变。
    """
    _revalidate = False
    _cred_id = 0
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT platform, endpoint, api_key_enc, runtime_credential_id "
                  "FROM grape_t_sandbox_provider_config WHERE id=?", (provider_id,))
        _old = c.fetchone()
        c.execute("UPDATE grape_t_sandbox_provider_config SET endpoint=?, api_key_enc=?, "
                  "extra_config=?, updated_by=? WHERE id=?",
                  (endpoint, api_key_enc, extra_config, updated_by, provider_id))
        _changed = int(c.rowcount or 0)
    if _old is not None and _changed:
        _platform = str(_old[0] or "").strip().lower()
        _conn_changed = (str(endpoint or "") != str(_old[1] or "")
                         or str(api_key_enc or "") != str(_old[2] or ""))
        _revalidate = bool(_platform == "devbox" and _conn_changed)
        try:
            _cred_id = int(_old[3] or 0)
        except (TypeError, ValueError):
            _cred_id = 0
    if _revalidate:
        requeue_provider_validation(provider_id, _cred_id, updated_by)
    return _changed


def requeue_provider_validation(provider_id: str, credential_id: int = 0,
                                created_by: str = "") -> dict:
    """连接配置变更后重开校验：Provider 置 pending + 幂等入队 ``validate_cred``。

    不新建存储：唯一权威仍是 Provider 行的 ``validation_status`` 与既有 worker
    job 表。状态写入复用 :func:`provider_validation.reset_pending`（清
    validation_error/validated_at），入队复用既有 ``enqueue_sandbox_worker_job``
    原语；无 Worker 时 job 保持 ``queued``，绝不伪造 ``valid``。

    幂等：已有 queued/running 的 ``validate_cred`` job 时复用，不重复入队。
    返回 ``{provider_id, status, job_id, queued, reason, deduplicated}``。
    """
    pid = str(provider_id or "").strip()
    info = {"provider_id": pid, "status": "", "job_id": "", "queued": False,
            "reason": "", "deduplicated": False}
    if not pid:
        info["reason"] = "provider_id_required"
        return info
    from src.domains.mgmt.provider_validation import reset_pending
    try:
        reset_pending(pid)
    except Exception as e:  # noqa: BLE001 - 状态写失败不阻断配置更新，留 revalidate 入口
        log.error(f"provider revalidate: pending write failed provider={pid}: {e}")
        info["reason"] = "validation_state_write_failed"
        info["error"] = str(e)[:300]
        return info
    from src.domains.mgmt.provider_validation import (
        invalidate_stale_jobs,
        reusable_validation_job,
        validate_cred_payload,
    )
    _payload = validate_cred_payload(pid, int(credential_id or 0))
    _fp = str(_payload.get("config_fingerprint") or "")
    info["status"] = "pending"
    # [P0] 配置已变 → 先作废指纹不一致的在途 job（旧结论不得背书新配置），
    # 再按新指纹幂等去重；租约过期的 running 也不再挡新 job。
    try:
        invalidate_stale_jobs(pid, _fp)
    except Exception as e:  # noqa: BLE001 - 清理失败不阻断重开校验
        log.warning(f"provider revalidate: stale job invalidation failed provider={pid}: {e}")
    _job_id = ""
    try:
        _job_id = reusable_validation_job(pid, _fp)
    except Exception as e:  # noqa: BLE001 - 去重读失败按未入队处理（宁可多一条）
        log.warning(f"provider revalidate: dedupe read failed provider={pid}: {e}")
        _job_id = ""
    if _job_id:
        info.update({"queued": True, "job_id": _job_id,
                     "reason": "already_queued", "deduplicated": True})
        return info
    try:
        info["job_id"] = enqueue_sandbox_worker_job(
            pid, "validate_cred", created_by=str(created_by or "")[:64],
            payload=_payload)
        info["queued"] = True
        info["reason"] = "queued"
    except Exception as e:  # noqa: BLE001 - 入队失败不回滚配置；revalidate 入口可补偿
        # 新建 DevBox Provider 的唯一校验入口：入队失败必须 ERROR 级留痕，并把
        # 错误放回 info 由调用方写进响应体（不能静默留 pending 等首次 claim 自愈）。
        log.error(f"provider revalidate: validate_cred enqueue failed provider={pid}: {e}")
        info["reason"] = "enqueue_failed"
        info["error"] = str(e)[:300]
    return info


def insert_sandbox_provider(provider_id: str, platform: str, endpoint: str, api_key_enc: str,
                            extra_config: str, enabled: int, max_sandboxes: int,
                            updated_by: str, runtime_credential_id: int) -> int:
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("INSERT INTO grape_t_sandbox_provider_config (id, platform, endpoint, api_key_enc, "
                  "extra_config, enabled, max_sandboxes, updated_by, runtime_credential_id) "
                  "VALUES (?,?,?,?,?,?,?,?,?)",
                  (provider_id, platform, endpoint, api_key_enc, extra_config, enabled,
                   max_sandboxes, updated_by, runtime_credential_id))
        return int(c.rowcount or 0)


def sandbox_template_id(provider_id: str, template_id: str) -> str:
    """(provider, template_id) 对应的行 id；不存在返回空串。"""
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT id FROM grape_t_sandbox_templates WHERE provider_id=? AND template_id=?",
                  (provider_id, template_id))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def insert_sandbox_template(row_id: str, name: str, provider_id: str, template_id: str,
                            alias: str, description: str, enabled: int,
                            created_by: str, now_iso: str, template_uid: str = "",
                            review_status: str = "draft",
                            source_status: str = "unknown",
                            source: str = "manual",
                            visibility: str = "global") -> int:
    if not template_uid:
        from src.kernel.sandbox_uid import new_row_uid
        template_uid = new_row_uid()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("INSERT INTO grape_t_sandbox_templates (id, name, provider_id, template_id, alias, "
                  "description, enabled, source, review_status, visibility, source_status, "
                  "template_uid, created_by, created_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (row_id, name, provider_id, template_id, alias, description, enabled,
                   source, review_status, visibility, source_status, template_uid,
                   created_by, now_iso, now_iso))
        return int(c.rowcount or 0)


def update_sandbox_template_scan(provider_id: str, template_id: str, *, name: str = "",
                                 description: str = "", now: str = "",
                                 probe_done: bool = False, probe_ok: bool = False,
                                 engines=None, source_error: str = "",
                                 source: str = "", visibility: str = "") -> str:
    """UPSERT metadata for an already-registered template after Worker report."""
    import json
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT id FROM grape_t_sandbox_templates WHERE provider_id=? AND template_id=?",
                  (provider_id, template_id))
        row = c.fetchone()
        if not row:
            return ""
        rid = row[0]
        c.execute(
            "UPDATE grape_t_sandbox_templates SET "
            "name=CASE WHEN name='' THEN ? ELSE name END, "
            "alias=CASE WHEN alias='' THEN ? ELSE alias END, "
            "description=CASE WHEN ?!='' THEN ? ELSE description END, "
            "source=CASE WHEN ?!='' THEN ? ELSE source END, "
            "visibility=CASE WHEN ?!='' THEN ? ELSE visibility END, "
            "source_status='ready', last_seen_at=?, source_checked_at=?, missing_since='', "
            "last_check_at=?, last_check_status=?, last_check_error=?, updated_at=? "
            "WHERE id=?",
            (name or template_id, name or "", description, description,
             source, source, visibility, visibility,
             now, now, now,
             "failed" if source_error else "ok", (source_error or "")[:500], now, rid))
        if probe_done:
            c.execute(
                "UPDATE grape_t_sandbox_templates SET probe_status=?, probe_error='', "
                "engines=?, last_probe_at=?, last_check_at=?, updated_at=? WHERE id=?",
                ("ok" if probe_ok else "failed", json.dumps(list(engines or []), ensure_ascii=False),
                 now, now, now, rid))
        return str(rid)


def sandbox_template_row(provider_id: str, template_id: str) -> tuple:
    """(id, enabled) —— 探测上报要按启用态决定 binding 走向。"""
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT id, enabled FROM grape_t_sandbox_templates "
                  "WHERE provider_id=%s AND template_id=%s", (provider_id, template_id))
        row = c.fetchone()
        return tuple(row) if row else ()


def sandbox_provider_scope(provider_id: str, cursor=None) -> str:
    from src.domains.mgmt.provider_credential_ref import resolve_provider_credential_id
    from src.domains.contracts.runtime_credentials_contract import credential_scope_owner

    cid = resolve_provider_credential_id(str(provider_id or ""), cursor=cursor)
    if not cid:
        return "global"
    try:
        info = credential_scope_owner(int(cid))
    except Exception as _e:  # noqa: BLE001
        log.warning(f"sandbox provider scope lookup failed provider={provider_id}: {_e}")
        return "global"
    return str((info or ("",))[0] or "").strip().lower() or "global"


def sandbox_template_visibility_for_scope(scope: str) -> str:
    s = str(scope or "").strip().lower()
    return s if s in ("user", "repo") else "global"


def sandbox_template_tombstoned(provider_id: str, template_id: str) -> bool:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT 1 FROM grape_t_sandbox_template_tombstones "
                  "WHERE provider_id=? AND template_id=? LIMIT 1",
                  (str(provider_id or ""), str(template_id or "")))
        return bool(c.fetchone())


def sandbox_template_tombstone_ids(provider_id: str) -> set[str]:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT template_id FROM grape_t_sandbox_template_tombstones "
                  "WHERE provider_id=?", (str(provider_id or ""),))
        return {str(r[0]) for r in (c.fetchall() or []) if str(r[0] or "")}


def _exec_ignore(c, table: str, cols: str, args) -> int:
    ph = ",".join("?" * len(args))
    c.execute(f"{_ignore_verb()} INTO {table} ({cols}) VALUES ({ph})", args)
    return int(c.rowcount or 0)


def record_sandbox_template_tombstone(provider_id: str, template_id: str, *,
                                      created_by: str = "", now: str = "",
                                      cursor=None) -> int:
    from datetime import datetime, timezone
    from src.kernel.sandbox_uid import new_row_uid

    _now = now or datetime.now(timezone.utc).isoformat()
    _pid, _tid = str(provider_id or ""), str(template_id or "")
    if not _pid or not _tid:
        return 0
    _args = (new_row_uid(), _pid, _tid, _now, str(created_by or "")[:64])
    if cursor is not None:
        return _exec_ignore(
            cursor, "grape_t_sandbox_template_tombstones",
            "id, provider_id, template_id, created_at, created_by", _args)
    with db_registry.cursor_for("mgmt", write=True) as c:
        return _exec_ignore(
            c, "grape_t_sandbox_template_tombstones",
            "id, provider_id, template_id, created_at, created_by", _args)


def _ignore_verb() -> str:
    from src.kernel.mysql_compat import get_db_backend
    return "INSERT IGNORE" if get_db_backend() == "mysql" else "INSERT OR IGNORE"


def clear_sandbox_template_tombstone(provider_id: str, template_id: str, *,
                                     cursor=None) -> int:
    _sql = ("DELETE FROM grape_t_sandbox_template_tombstones "
            "WHERE provider_id=? AND template_id=?")
    _args = (str(provider_id or ""), str(template_id or ""))
    if cursor is not None:
        cursor.execute(_sql, _args)
        return int(cursor.rowcount or 0)
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute(_sql, _args)
        return int(c.rowcount or 0)


def _suppression_query_with(c, provider_id: str, engine_type: str, template_db_id) -> bool:
    c.execute("SELECT 1 FROM grape_t_engine_template_binding_suppressions "
              "WHERE provider_id=? AND engine_type=? AND template_id=? LIMIT 1",
              (str(provider_id or ""), str(engine_type or ""), str(template_db_id or "")))
    return bool(c.fetchone())


def _suppression_clear_with(c, provider_id: str, engine_type: str, template_db_id) -> int:
    c.execute("DELETE FROM grape_t_engine_template_binding_suppressions "
              "WHERE provider_id=? AND engine_type=? AND template_id=?",
              (str(provider_id or ""), str(engine_type or ""), str(template_db_id or "")))
    return int(c.rowcount or 0)


def sandbox_binding_suppressed(provider_id: str, engine_type: str,
                               template_db_id) -> bool:
    with db_registry.cursor_for("mgmt") as c:
        return _suppression_query_with(c, provider_id, engine_type, template_db_id)


def record_sandbox_binding_suppression(provider_id: str, engine_type: str,
                                       template_db_id, *, created_by: str = "",
                                       now: str = "", cursor=None) -> int:
    from datetime import datetime, timezone
    from src.kernel.sandbox_uid import new_row_uid

    _now = now or datetime.now(timezone.utc).isoformat()
    _args = (new_row_uid(), str(provider_id or ""), str(engine_type or ""),
             str(template_db_id or ""), _now, str(created_by or "")[:64])
    if cursor is not None:
        return _exec_ignore(
            cursor, "grape_t_engine_template_binding_suppressions",
            "id, provider_id, engine_type, template_id, created_at, created_by", _args)
    with db_registry.cursor_for("mgmt", write=True) as c:
        return _exec_ignore(
            c, "grape_t_engine_template_binding_suppressions",
            "id, provider_id, engine_type, template_id, created_at, created_by", _args)


def clear_sandbox_binding_suppression(provider_id: str, engine_type: str,
                                      template_db_id, *, cursor=None) -> int:
    if cursor is not None:
        return _suppression_clear_with(cursor, provider_id, engine_type, template_db_id)
    with db_registry.cursor_for("mgmt", write=True) as c:
        return _suppression_clear_with(c, provider_id, engine_type, template_db_id)


# ── 沙箱配置读侧（runtime 执行链读管理面配置）────────────────────────────
# ── 出口策略读侧（runtime 执行链按技能查放行策略）──────────────────────
def channel_access_token(grape_user_id: str, provider: str) -> str:
    """该用户在该渠道的 OAuth access_token 密文（status IN (1,4) 首条）；无行返回空串。

    解密仍由调用方做（credential_crypto 归 mgmt，但明文不出域）。
    """
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT access_token FROM external_identities "
                  "WHERE grape_user_id=%s AND provider=%s AND status IN (1,4) LIMIT 1",
                  (str(grape_user_id), provider))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def egress_policy_for_skill(skill_name: str) -> str:
    """该技能的放行策略（skill_scope 降序取第一条）；无行返回空串。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT policy FROM grape_t_egress_admin_policy WHERE skill_name=%s "
                  "ORDER BY skill_scope DESC LIMIT 1", (skill_name,))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def egress_admin_exceptions() -> list[tuple]:
    """(host, host_type, ports, methods, scope, scope_target, skill_digest) —— 生效中的放行例外。

    原 SQL 用 datetime('now')（SQLite 语法），这里改 CURRENT_TIMESTAMP，MySQL/MariaDB/SQLite 都认。
    """
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT host, host_type, ports, methods, scope, scope_target, skill_digest "
                  "FROM grape_t_egress_admin_exception "
                  "WHERE is_active=1 AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)")
        return [tuple(r) for r in c.fetchall()]


def egress_policy_global() -> str:
    """全局兜底策略（skill_name='*'）；无行返回空串。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT policy FROM grape_t_egress_admin_policy WHERE skill_name='*' LIMIT 1")
        row = c.fetchone()
        return str(row[0] or "") if row else ""


# ── 沙箱任务代理令牌（runtime 签发/校验，表归 mgmt）────────────────────
def upsert_task_proxy_token(row_id: str, task_id: str, token_hash: str, backend_name: str,
                            expires_at: str) -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute("REPLACE INTO grape_t_task_proxy_tokens "
                  "(id, task_id, token_hash, backend_name, expires_at) VALUES (%s,%s,%s,%s,%s)",
                  (row_id, task_id, token_hash, backend_name, expires_at))
        return int(c.rowcount or 0)


def task_proxy_token_row(token_hash: str) -> tuple:
    """(task_id, backend_name, expires_at)；无行返回 ()。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT task_id, backend_name, expires_at FROM grape_t_task_proxy_tokens "
                  "WHERE token_hash=%s", (token_hash,))
        row = c.fetchone()
        return tuple(row) if row else ()


def _exec_llm_cred_row(sql: str, args: tuple) -> tuple:
    """LLM 凭据查询的方言安全执行（2026-12-03 部署事故回归；QA 复审 F1 整改）。

    此前两处直写 `%s` 并经 db_registry.cursor("mgmt") 执行：单库 SQLite 拓扑下
    该游标回落为原生 sqlite3 —— `%s` 原样执行即 `near "%": syntax error`，
    每个任务第一条 env assembly 就报 stage=select_llm_cred 失败。占位符修法
    与 fetch_rows 同口径：own-DSN 路径原样（pymysql `%s`），本地库路径按
    后端切换 `?`。

    F1（REQ-D14 判官同源）：本地回退的连接不再走 db_registry.cursor("mgmt")
    ——route_of("mgmt")=="local" 时 domain_db 对非 mgmt 角色进程返回 None，
    RuntimeError 经 env assembly 统一异常出口落成 llm_cred_missing(env_error)，
    与 near "%" 同一出口、症状只是换了个异常形态。改走
    db_registry.cursor_for("mgmt")（域侧 public 单点约定，见
    src/kernel/db_registry.py::cursor_for 的注释）：local 路由用进程主库
    （session_manager.db，带 db_lock），与进程角色无关。

    占位符翻译用朴素 replace 的前提（QA 复审 O4）：入参 SQL 是本模块常量
    字面量、不含字面 `%s` 文本；新增调用点若需动态拼接 SQL 不得走本原语。
    """
    if db_registry.uses_own_dsn("mgmt"):
        with db_registry.cursor("mgmt") as c:
            c.execute(sql, args)
            row = c.fetchone()
            return tuple(row) if row else ()
    from src.kernel.session_manager import _is_mysql_backend

    if not _is_mysql_backend():
        # QA C-1 整改（2026-12-05）：replace 前提显式化——SQL 中每个 '%' 记号必须
        # 恰是 '%s' 占位符。出现 LIKE '%x%' / 字面 '%%' 时朴素 replace 会静默损坏
        # 查询（'%x%' → '?x?'，结果错但不报错），此处直接拒绝而非静默翻译。
        if any(sql[i + 1 : i + 2] != "s" for i, ch in enumerate(sql) if ch == "%"):
            raise ValueError(
                "_exec_llm_cred_row: SQL contains a literal '%' outside '%s' "
                "placeholders; naive dialect translation is unsafe for this query")

    with db_registry.cursor_for("mgmt") as c:
        c.execute(sql if _is_mysql_backend() else sql.replace("%s", "?"), args)
        row = c.fetchone()
        return tuple(row) if row else ()


def repo_llm_credential_row(repo_key: str, engine_type: str) -> tuple:
    """(provider, api_key_enc, base_url, model) —— 仓库级 LLM 凭据，enabled=1 首条。

    engine_type 传具体引擎名或 'common'（通用兜底）；无行返回 ()。
    """
    return _exec_llm_cred_row(
        "SELECT provider, api_key_enc, base_url, model FROM grape_t_repo_llm_credentials "
        "WHERE repo_key=%s AND engine_type=%s AND enabled=1 LIMIT 1",
        (repo_key, engine_type))


def user_llm_credential_row(user_id, engine_type: str = "common", any_user: bool = False) -> tuple:
    """(provider, api_key_enc, base_url, model) —— 用户级 LLM 凭据，enabled=1 首条。

    any_user=True 时忽略 user_id（系统级兜底：用户无凭据 / A2A 任务 user_id=0）。
    """
    if any_user:
        sql = ("SELECT provider, api_key_enc, base_url, model FROM grape_t_user_llm_credentials "
               "WHERE engine_type=%s AND enabled=1 LIMIT 1")
        args = (engine_type,)
    else:
        sql = ("SELECT provider, api_key_enc, base_url, model FROM grape_t_user_llm_credentials "
               "WHERE user_id=%s AND engine_type=%s AND enabled=1 LIMIT 1")
        args = (user_id, engine_type)
    return _exec_llm_cred_row(sql, args)


def system_llm_credential_row(engine_type: str = "common") -> tuple:
    """(provider, api_key_enc, base_url, model) —— 系统级 LLM 凭据，enabled=1 首条。

    全局场景唯一允许的 LLM 来源；不读取 user/repo 凭据。
    """
    return _exec_llm_cred_row(
        "SELECT provider, api_key_enc, base_url, model FROM grape_t_system_llm_credentials "
        "WHERE engine_type=%s AND enabled=1 LIMIT 1",
        (engine_type,))


def system_llm_configured_engine_types() -> set:
    """已启用的系统 LLM 引擎集合（``engine_type``，含 ``common``）。

    管理台列表按 Provider 判「系统 LLM 是否配置」时，逐 (provider, engine) 调
    ``system_llm_credential_row`` 会形成 N+1；配置状态只取决于「该 engine_type 是否
    存在 enabled=1 的行」，一条 DISTINCT 查询即可得出同一结论（行内容由选择器按需读）。
    读失败原样抛出，由调用方降级 unknown（不伪造「未配置」）。
    """
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT DISTINCT engine_type FROM grape_t_system_llm_credentials "
                  "WHERE enabled=1")
        return {str(r[0] or "").strip() for r in (c.fetchall() or []) if r}


def list_system_llm_credentials() -> list[dict]:
    """管理台列表：不回显 api_key 明文，只返回 has_key。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT id, engine_type, provider, api_key_enc, base_url, model, enabled, "
                  "created_by, updated_by, created_at, updated_at "
                  "FROM grape_t_system_llm_credentials ORDER BY engine_type")
        rows = c.fetchall()
    return [
        {"id": r[0], "engine_type": r[1], "provider": r[2], "has_key": bool(r[3]),
         "base_url": r[4], "model": r[5], "enabled": bool(r[6]),
         "created_by": r[7], "updated_by": r[8], "created_at": r[9], "updated_at": r[10]}
        for r in rows
    ]


def engine_sandbox_whitelist_rows(backend_name: str) -> list[tuple]:
    """(id, backend_name, domain, method, path_prefix, scheme, port) —— 该后端的完整白名单行。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT id, backend_name, domain, method, path_prefix, scheme, port "
                  "FROM grape_t_engine_sandbox_whitelist WHERE backend_name=%s", (backend_name,))
        return [tuple(r) for r in c.fetchall()]


def purge_task_proxy_tokens(task_id: str) -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute("DELETE FROM grape_t_task_proxy_tokens WHERE task_id=%s", (task_id,))
        return int(c.rowcount or 0)


# ── 账号 id 解析（runtime 引擎注册按用户名找 mgmt 账号）──────────────────
def active_account_id_by_username(username: str) -> str:
    """status=1 的账号 id（D105 后 id 域为 UUID 字符串，按字符串返回）；无行返回空串。

    [D105 修复 2026-12-02] 原实现 `int((row or [0])[0] or 0)` 在 uuid 主键下抛
    ValueError("invalid literal for int()")——whoami（routes/runtime.py:755）的
    owner 解析每次都走 except，控制台日志被 "owner id resolution failed" 刷屏。
    调用方（runtime.py:752）只做 `or None` 真值判定 + `str()` 落 owner_id，空串
    语义与原 0 哨兵等价。
    """
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT id FROM grape_accounts WHERE username=%s AND status=1 LIMIT 1", (username,))
        row = c.fetchone()
        _id = (row or [None])[0]
        return str(_id) if _id not in (None, "") else ""


def sandbox_provider_owned_by(provider_id: str, credential_id: int) -> bool:
    """provider 是否属于该凭据（worker 上报越权校验）。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT 1 FROM grape_t_sandbox_provider_config "
                  "WHERE id=%s AND runtime_credential_id=%s", (provider_id, credential_id))
        return c.fetchone() is not None


def sandbox_provider_capacity_config(provider_id: str) -> dict:
    """provider 容量配置（Issue #4814 唯一口径）：``{max, enabled, configured}``。

    缺行 → ``{"max": 0, "enabled": False, "configured": False}``。认领准入容量闸、
    容量看板、``active-sandboxes`` 流控接口三处**必须**经本函数取 max/enabled，
    禁止各自写 `max_sandboxes or 10` / 只取 `enabled=1` 行等分叉口径
    （缺行在准入侧是 fail-open，不能被观测侧画成「满」或「未配置的 10」）。
    """
    pid = str(provider_id or "").strip()
    if not pid:
        return {"max": 0, "enabled": False, "configured": False}
    with db_registry.cursor("mgmt") as c:
        # 占位符用 ?：mgmt 域无自有 DSN 时 cursor("mgmt") 回落进程主库，SQLite 后端
        # 是裸 sqlite3 游标（%s 直接 OperationalError → 容量闸读 max 恒 fail-open）；
        # MySQL 侧由 mysql_compat / _CompatCursor 统一翻译，两拓扑同构。
        c.execute("SELECT max_sandboxes, enabled FROM grape_t_sandbox_provider_config "
                  "WHERE id=?", (pid,))
        row = c.fetchone()
    if not row:
        return {"max": 0, "enabled": False, "configured": False}
    return {"max": int((row[0] if row[0] is not None else 0) or 0),
            "enabled": bool(row[1] if row[1] is not None else 1),
            "configured": True}


def sandbox_provider_max_sandboxes(provider_id: str) -> int:
    """provider 允许的最大沙箱数（缺行 / 未启用返回 0 → 认领侧 fail-open）。"""
    cfg = sandbox_provider_capacity_config(provider_id)
    return int(cfg["max"]) if cfg["enabled"] else 0


def sandbox_provider_capacity_rows(provider_ids=None) -> list[tuple]:
    """容量看板用：(id, platform, max_sandboxes)——enabled provider 行（Issue #4814 D）。

    ``provider_ids`` 为空 → 全量 enabled 行（运营看板）；给了列表 → 只取这些 id
    （调用方已按凭据/权限圈定范围，本函数不再做归属校验）。
    """
    keys = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    with db_registry.cursor("mgmt") as c:
        if keys:
            ph = ",".join(["?"] * len(keys))
            c.execute("SELECT id, platform, max_sandboxes FROM grape_t_sandbox_provider_config "
                      f"WHERE enabled=1 AND id IN ({ph})", tuple(keys))
        else:
            c.execute("SELECT id, platform, max_sandboxes FROM grape_t_sandbox_provider_config "
                      "WHERE enabled=1 ORDER BY platform, id")
        return [(r[0], r[1] or "", int(r[2] or 0)) for r in (c.fetchall() or [])]


def sandbox_provider_validation_states(provider_ids) -> dict:
    """Provider 凭据校验状态（worker-pull 延迟校验；mgmt 单一写者）。

    返回 ``{provider_id: {validation_status, validation_error, validated_at,
    validation_job_active, effective_state, reason}}``。``validating`` 是读时派生态
    （stored=pending 且存在 running 校验 job），不落库——Worker 丢租约后不会把
    Provider 永久钉在 validating。状态机与写路径见
    ``src.domains.mgmt.provider_validation``。
    """
    from src.domains.mgmt.provider_validation import read_states
    return read_states(provider_ids)


def sandbox_templates_for_backfill() -> list[tuple]:
    """(provider_id, template_id, name) —— 全量模板行，probe 历史行回填匹配用。

    回填只做「同 provider 唯一前缀命中」，匹配逻辑留在 runtime
    (``engine.sandbox_template_backfill``)；本原语只负责把行取回来，SQL 与连接
    路由归 mgmt 域。
    """
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT provider_id, template_id, name FROM grape_t_sandbox_templates")
        return [tuple(r) for r in (c.fetchall() or [])]


def sandbox_template_ready(provider_id: str, engine_type: str = "",
                           template_id: str = "") -> tuple:
    """(ready, reason) —— 该 provider 名下的模板/绑定是否可被调度。

    Issue #24 根因：引擎 runtime_info 里的 template_id 会随平台模板删除而失效，
    但注册表（enabled/last_check_status）与绑定（status）仍是旧值。认领/建箱前
    必须按 provider 作用域同时校验两侧，否则会把一个已失效的模板当成「次 provider」
    来跑，失败再把整个任务拖死。

    ready 判定：
      - (provider_id, template_id) 行存在、enabled=1、last_check_status 为 ok/ready、
        missing_since 为空；
      - 若存在该 (provider, engine_type) 绑定，则必须有一条 active 绑定指向该行；
        没有绑定时保持历史行为（放行），由建箱失败兜底。
    """
    _pid = str(provider_id or "").strip()
    _tid = str(template_id or "").strip()
    _engine = str(engine_type or "").strip()
    if not _pid or not _tid:
        return (True, "no_template_scope")
    try:
        with db_registry.cursor("mgmt") as c:
            try:
                c.execute("SELECT id, enabled, COALESCE(last_check_status,''), "
                          "COALESCE(missing_since,'') FROM grape_t_sandbox_templates "
                          "WHERE provider_id=%s AND template_id=%s", (_pid, _tid))
                row = c.fetchone()
            except Exception:
                # 旧库缺 missing_since：降级两列判定，不让缺列把模板全判死
                c.execute("SELECT id, enabled, COALESCE(last_check_status,'') "
                          "FROM grape_t_sandbox_templates "
                          "WHERE provider_id=%s AND template_id=%s", (_pid, _tid))
                _r = c.fetchone()
                row = (_r[0], _r[1], _r[2], "") if _r else None
            if not row:
                return (False, "template_not_registered")
            _row_id, _enabled, _status, _missing = (
                str(row[0] or ""), row[1], str(row[2] or "").lower(), str(row[3] or ""))
            if not int(_enabled or 0):
                return (False, "template_disabled")
            if _status not in ("", "ok", "ready"):
                return (False, f"template_{_status or 'unverified'}")
            if _missing:
                return (False, "template_missing")
            try:
                c.execute("SELECT template_id, status FROM grape_t_engine_template_binding "
                          "WHERE provider_id=%s AND engine_type=%s", (_pid, _engine))
                _bindings = c.fetchall() or []
            except Exception as _be:  # noqa: BLE001 - 绑定表缺失按无绑定放行
                _bindings = []
                log.warning(f"sandbox_template_ready: binding probe failed "
                            f"(provider={_pid} engine={_engine or '-'}): {_be}")
            if _bindings:
                _active = [b for b in _bindings
                           if str(b[1] or "").strip().lower() in ("active", "enabled", "1")]
                if not any(str(b[0] or "") == _row_id for b in _active):
                    return (False, "binding_disabled")
            return (True, "ready")
    except Exception as e:  # noqa: BLE001 - 读失败 fail-open，交给建箱失败兜底
        log.warning(f"sandbox_template_ready probe failed "
                    f"(provider={_pid} template={_tid}): {e}")
        return (True, "probe_failed")


def sandbox_template_unavailable(provider_id: str, template_id: str, error: str = "") -> int:
    """收敛失效模板：置 not_found/停用，并停用指向该行的绑定。返回受影响行数。"""
    from datetime import datetime, timezone
    _pid = str(provider_id or "").strip()
    _tid = str(template_id or "").strip()
    if not _pid or not _tid:
        return 0
    _now = datetime.now(timezone.utc).isoformat()
    _n = 0
    try:
        with db_registry.cursor_for("mgmt", write=True) as c:
            _row = None
            try:
                c.execute("SELECT id FROM grape_t_sandbox_templates "
                          "WHERE provider_id=%s AND template_id=%s", (_pid, _tid))
                _row = c.fetchone()
            except Exception:
                _row = None
            try:
                c.execute(
                    "UPDATE grape_t_sandbox_templates SET enabled=0, "
                    "last_check_status='not_found', last_check_error=%s, "
                    "last_check_at=%s, missing_since=%s, updated_at=%s "
                    "WHERE provider_id=%s AND template_id=%s",
                    (str(error or "template not found on platform")[:500], _now, _now,
                     _now, _pid, _tid))
            except Exception:
                # 旧库缺 missing_since：只写 enabled/status/error
                c.execute(
                    "UPDATE grape_t_sandbox_templates SET enabled=0, "
                    "last_check_status='not_found', last_check_error=%s, "
                    "last_check_at=%s, updated_at=%s "
                    "WHERE provider_id=%s AND template_id=%s",
                    (str(error or "template not found on platform")[:500], _now, _now,
                     _pid, _tid))
            _n += int(c.rowcount or 0)
            if _row and _row[0]:
                c.execute(
                    "UPDATE grape_t_engine_template_binding SET status='disabled', "
                    "updated_at=%s WHERE provider_id=%s AND template_id=%s "
                    "AND status<>'disabled'", (_now, _pid, str(_row[0])))
                _n += int(c.rowcount or 0)
    except Exception as e:  # noqa: BLE001 - 收敛失败只留痕，不阻断回队
        log.warning(f"sandbox_template_unavailable converge failed "
                    f"(provider={_pid} template={_tid}): {e}")
        return 0
    log.warning(f"sandbox_template_unavailable: provider={_pid} template={_tid} "
                f"rows={_n} error={(str(error or ''))[:200]}")
    return _n


def engine_provider_template(runtime_id) -> tuple:
    """runtime_id → (provider_id, engine_type, template_id)；读不到返回空三元组。

    A11：``agent_runtimes`` 归 runtime 域所有，本函数只做兼容委托；真正的读取在
    ``contracts.sandbox_jobs_contract.engine_provider_template``（实现仍在
    runtime.public），mgmt 不再持有 runtime 连接。
    """
    from src.domains.contracts.sandbox_jobs_contract import engine_provider_template as _impl

    return tuple(_impl(runtime_id) or ("", "", ""))


def sandbox_template_candidates(engine_like: str) -> list[tuple]:
    """(template_id, provider_id, engines, updated_at) —— engines LIKE 且启用且探测通过的行。

    原 SQL 在库里用 ORDER BY CASE provider ... 做优先级排序（依赖调用方传入的
    platform 顺序）。跨库后排序挪到调用方 Python 侧做，这里只取候选集。
    平台名由调用方经 ``sandbox_provider_platform(provider_id)`` 解析。
    """
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT template_id, provider_id, engines, updated_at FROM grape_t_sandbox_templates "
                  "WHERE engines LIKE %s AND enabled=1 AND last_check_status='ok'",
                  (engine_like,))
        return [tuple(r) for r in c.fetchall()]


def sandbox_template_provider_of(template_id: str) -> tuple:
    """template_id → (template_id, provider_id)，执行链解析模板归属用。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT template_id, provider_id FROM grape_t_sandbox_templates WHERE template_id=%s",
                  (template_id,))
        row = c.fetchone()
        return tuple(row) if row else ()


def template_policy_for_scope(scope: str):
    """模板治理策略（按凭据 scope）。runtime 侧只经本入口取策略。

    薄包装：策略表与判定留在 ``mgmt.template_policy``，本函数不复制任何逻辑。
    """
    from src.domains.mgmt.template_policy import policy_for_scope as _impl

    return _impl(scope)


def engine_sandbox_mode(runtime_id, engine_name: str) -> tuple:
    """(sandbox_mode, degrade_policy)；键是 (runtime_id, engine_name)。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT sandbox_mode, degrade_policy FROM grape_t_engine_sandbox_config "
                  "WHERE runtime_id=%s AND engine_name=%s", (runtime_id, engine_name))
        row = c.fetchone()
        return tuple(row) if row else ()


def engine_sandbox_provider_of(runtime_id, engine_name: str, allowed_providers) -> str:
    """该 engine 绑定的 provider 平台，仅当平台在 allowed_providers 内。

    引擎级归属在 ``grape_t_engine_template_binding``（engine_type → provider_id），
    平台名由 ``grape_t_sandbox_provider_config`` 解析。runtime_id 保留形参稳住调用
    方契约——引擎级绑定本身无 runtime 维度。
    """
    keys = [str(x) for x in (allowed_providers or []) if x]
    if not keys:
        return ""
    ph = ",".join(["%s"] * len(keys))
    with db_registry.cursor("mgmt") as c:
        c.execute(f"SELECT pc.platform FROM grape_t_engine_template_binding b "
                  f"JOIN grape_t_sandbox_provider_config pc ON pc.id = b.provider_id "
                  f"WHERE b.engine_type=%s AND pc.enabled=1 AND pc.platform IN ({ph}) LIMIT 1",
                  (engine_name, *keys))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def any_engine_sandbox_provider(allowed_providers) -> str:
    """任意启用 Provider 的 platform，仅当平台在 allowed_providers 内（无 runtime 上下文时兜底）。"""
    keys = [str(x) for x in (allowed_providers or []) if x]
    if not keys:
        return ""
    ph = ",".join(["%s"] * len(keys))
    with db_registry.cursor("mgmt") as c:
        c.execute(f"SELECT platform FROM grape_t_sandbox_provider_config "
                  f"WHERE enabled=1 AND platform IN ({ph}) LIMIT 2", tuple(keys))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def engine_sandbox_paths_of(backend_name: str) -> list[tuple]:
    """后端挂载路径 (path, access) 列表。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT path, access FROM grape_t_engine_sandbox_paths WHERE backend_name=%s",
                  (backend_name,))
        return [tuple(r) for r in c.fetchall()]


def engine_sandbox_toggles() -> list[tuple]:
    """全部引擎的 (engine_type, sandbox_on)。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT engine_type, sandbox_on FROM grape_t_engine_sandbox_toggle")
        return [tuple(r) for r in c.fetchall()]


def engine_sandbox_whitelist_domains(backend_name: str) -> list[str]:
    """该后端可访问的域名白名单（去重）。"""
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT DISTINCT domain FROM grape_t_engine_sandbox_whitelist WHERE backend_name=%s",
                  (backend_name,))
        return [str(r[0]) for r in c.fetchall()]


def count_engine_sandbox_whitelist() -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT COUNT(*) FROM grape_t_engine_sandbox_whitelist")
        return int((c.fetchone() or [0])[0] or 0)


def disable_sandbox_template_bindings(provider_id: str, template_db_id, now_iso: str) -> int:
    """模板被禁用时把 detected/空态 binding 降级为 disabled。返回影响行数。"""
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("UPDATE grape_t_engine_template_binding SET status='disabled', updated_at=? "
                  "WHERE provider_id=? AND template_id=? AND status IN ('detected', '')",
                  (now_iso, provider_id, template_db_id))
        return int(c.rowcount or 0)


def enqueue_sandbox_template_probe_job(cursor, provider_id: str, template_db_id,
                                       template_ref: str, created_by: str, now: str,
                                       *, skip_terminal_failed: bool = False) -> dict:
    """在既有写事务内入队一条 probe job，统一 active/失败终态/并发门/去重口径。

    返回 ``{"job_id", "inserted", "status"}``；``status`` 为
    queued/reused/skipped_failed/conflict。并发门满时原样抛出 429。
    """
    from src.domains.mgmt.admin import global_workers_probe as _gp
    from src.kernel.sandbox_uid import new_row_uid

    if skip_terminal_failed:
        cursor.execute(
            "SELECT status FROM grape_t_sandbox_worker_jobs "
            "WHERE provider_id=? AND template_db_id=? AND job_type='probe' "
            "ORDER BY created_at DESC, id DESC LIMIT 1", (provider_id, template_db_id))
        _latest = cursor.fetchone()
        if _latest and str(_latest[0] or "").lower() in ("dead_letter", "failed"):
            return {"job_id": "", "inserted": 0, "status": "skipped_failed"}
    active = _gp._probe_active_job_id(cursor, provider_id, template_db_id)
    if active:
        return {"job_id": active, "inserted": 0, "status": "reused"}
    _gp._probe_concurrency_guard(cursor, provider_id)
    job_id = new_row_uid()
    inserted = _gp._insert_probe_job_if_absent(
        cursor, job_id, provider_id, template_db_id, template_ref,
        str(created_by or "")[:64], now, "worker")
    if int(inserted or 0) > 0:
        return {"job_id": job_id, "inserted": 1, "status": "queued"}
    active = _gp._probe_active_job_id(cursor, provider_id, template_db_id)
    if active:
        return {"job_id": active, "inserted": 0, "status": "reused"}
    return {"job_id": "", "inserted": 0, "status": "conflict"}


def schedule_sandbox_template_probe_jobs(provider_id: str, *, scope: str | None = None,
                                         created_by: str = "template-probe-scheduler") -> dict:
    """服务端自动排程 Probe job：pending/stale/failed 的已发布启用模板。

    只对 user/repo scope 生效（global 管理台既有流程不变）。复用 worker job
    体系的容量门、并发门、去重与失败次数上限：最近一次 probe job 已终态失败/
    死信的模板不再自动重排，由用户面 Probe 入口显式触发。
    """
    from src.domains.mgmt.admin import global_workers_probe as _gp

    pid = str(provider_id or "").strip()
    if not pid:
        return {"scheduled": 0, "job_ids": [], "skipped": "no_provider"}
    _scope = str(scope or sandbox_provider_scope(pid)).strip().lower()
    if _scope not in ("user", "repo"):
        return {"scheduled": 0, "job_ids": [], "skipped": "scope"}
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT enabled FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        prow = c.fetchone()
        if not prow:
            return {"scheduled": 0, "job_ids": [], "skipped": "provider_missing"}
        if not int(prow[0] or 0):
            return {"scheduled": 0, "job_ids": [], "skipped": "provider_disabled"}
        c.execute(
            "SELECT t.id, t.template_id FROM grape_t_sandbox_templates t "
            "WHERE t.provider_id=? AND COALESCE(t.review_status,'')='published' "
            "AND COALESCE(t.enabled,0)=1 AND COALESCE(t.source_status,'')='ready' "
            "AND COALESCE(t.probe_status,'pending') IN ('pending','stale','failed') "
            "AND COALESCE(t.template_id,'')<>'' ORDER BY t.id", (pid,))
        candidates = [(str(r[0] or ""), str(r[1] or "")) for r in (c.fetchall() or [])
                      if str(r[0] or "") and str(r[1] or "")]
    if not candidates:
        return {"scheduled": 0, "job_ids": [], "skipped": "no_candidates"}
    try:
        _gp._probe_capacity_admission(pid)
    except Exception as _cap_err:  # noqa: BLE001 - 容量不足/读取失败都不阻断已有排程判定
        log.warning(f"template probe auto schedule skipped provider={pid}: {_cap_err}")
        return {"scheduled": 0, "job_ids": [], "skipped": "capacity"}
    scheduled: list[str] = []
    with db_registry.cursor_for("mgmt", write=True) as c:
        for tpl_db_id, tpl_ref in candidates:
            try:
                res = enqueue_sandbox_template_probe_job(
                    c, pid, tpl_db_id, tpl_ref,
                    str(created_by or "template-probe-scheduler")[:64],
                    datetime.now(timezone.utc).isoformat(), skip_terminal_failed=True)
            except Exception as _e:  # noqa: BLE001 - 并发门满/写失败即停止，下轮再推进
                log.warning(f"template probe auto schedule stopped provider={pid}: {_e}")
                break
            if res["status"] == "queued":
                scheduled.append(res["job_id"])
            elif res["status"] in ("reused", "skipped_failed"):
                continue
            else:
                break
    if scheduled:
        log.info(f"template probe auto scheduled provider={pid} jobs={len(scheduled)}")
    return {"scheduled": len(scheduled), "job_ids": scheduled, "skipped": ""}


def count_manual_sandbox_bindings(provider_id: str, engine_type: str) -> int:
    """(provider, engine) 上手工/存量 manual binding 数 —— manual 恒赢判定。"""
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT COUNT(*) FROM grape_t_engine_template_binding "
                  "WHERE provider_id=? AND engine_type=? "
                  "AND status NOT IN ('detected', '', 'disabled')",
                  (provider_id, engine_type))
        return int((c.fetchone() or [0])[0] or 0)


def _binding_suppressed_with(c, provider_id: str, engine_type: str, template_db_id) -> bool:
    return _suppression_query_with(c, provider_id, engine_type, template_db_id)


def _upsert_sandbox_binding_with(c, provider_id: str, engine_type: str, template_db_id,
                                 now_iso: str, engine_version: str = "",
                                 new_row_id: str = "") -> str:
    if _binding_suppressed_with(c, provider_id, engine_type, template_db_id):
        return "suppressed"
    c.execute("SELECT id, status FROM grape_t_engine_template_binding "
              "WHERE provider_id=? AND engine_type=? AND template_id=?",
              (provider_id, engine_type, template_db_id))
    row = c.fetchone()
    if row:
        if str(row[1] or "").lower() == "manual":
            return "manual"
        c.execute("UPDATE grape_t_engine_template_binding SET status='detected', "
                  "engine_version=?, updated_at=? WHERE id=?",
                  (engine_version, now_iso, row[0]))
        return "updated"
    from src.kernel.sandbox_uid import new_row_uid as _nru
    c.execute("INSERT INTO grape_t_engine_template_binding (id, provider_id, engine_type, template_id, "
              "status, engine_version, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
              (new_row_id or _nru(), provider_id, engine_type, template_db_id, "detected",
               engine_version, now_iso, now_iso))
    return "inserted"


def upsert_sandbox_template_binding(provider_id: str, engine_type: str, template_db_id,
                                    engine_version: str, now_iso: str, new_row_id: str = "",
                                    cursor=None) -> str:
    """按 (provider, engine, template) 三元组 upsert binding，返回 updated/inserted/manual/suppressed。"""
    if cursor is not None:
        return _upsert_sandbox_binding_with(
            cursor, provider_id, engine_type, template_db_id, now_iso,
            engine_version, new_row_id)
    with db_registry.cursor_for("mgmt", write=True) as c:
        return _upsert_sandbox_binding_with(
            c, provider_id, engine_type, template_db_id, now_iso,
            engine_version, new_row_id)


def _bind_manual_sandbox_template_binding_with(c, provider_id: str, engine_type: str,
                                               template_db_id, now_iso: str,
                                               clear_suppression: bool) -> str:
    if clear_suppression:
        _suppression_clear_with(c, provider_id, engine_type, template_db_id)
    c.execute("SELECT id FROM grape_t_engine_template_binding "
              "WHERE provider_id=? AND engine_type=? AND template_id=?",
              (provider_id, engine_type, template_db_id))
    row = c.fetchone()
    if row:
        c.execute("UPDATE grape_t_engine_template_binding SET status='manual', "
                  "updated_at=? WHERE id=?", (now_iso, row[0]))
        return "updated"
    from src.kernel.sandbox_uid import new_row_uid as _nru
    c.execute("INSERT INTO grape_t_engine_template_binding (id, provider_id, engine_type, template_id, "
              "status, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
              (_nru(), provider_id, engine_type, template_db_id, "manual", now_iso, now_iso))
    return "inserted"


def bind_manual_sandbox_template_binding(provider_id: str, engine_type: str, template_db_id,
                                         now_iso: str, *, clear_suppression: bool = True,
                                         cursor=None) -> str:
    if cursor is not None:
        return _bind_manual_sandbox_template_binding_with(
            cursor, provider_id, engine_type, template_db_id, now_iso, clear_suppression)
    with db_registry.cursor_for("mgmt", write=True) as c:
        return _bind_manual_sandbox_template_binding_with(
            c, provider_id, engine_type, template_db_id, now_iso, clear_suppression)


def _unbind_sandbox_template_binding_with(c, provider_id: str, engine_type: str,
                                          template_db_id, now_iso: str,
                                          created_by: str) -> int:
    from src.kernel.sandbox_uid import new_row_uid as _nru
    c.execute("DELETE FROM grape_t_engine_template_binding "
              "WHERE provider_id=? AND engine_type=? AND template_id=?",
              (provider_id, engine_type, template_db_id))
    removed = int(c.rowcount or 0)
    _exec_ignore(
        c, "grape_t_engine_template_binding_suppressions",
        "id, provider_id, engine_type, template_id, created_at, created_by",
        (_nru(), provider_id, engine_type, template_db_id, now_iso,
         str(created_by or "")[:64]))
    return removed


def unbind_sandbox_template_binding(provider_id: str, engine_type: str, template_db_id,
                                    now_iso: str, *, created_by: str = "",
                                    cursor=None) -> int:
    if cursor is not None:
        return _unbind_sandbox_template_binding_with(
            cursor, provider_id, engine_type, template_db_id, now_iso, created_by)
    with db_registry.cursor_for("mgmt", write=True) as c:
        return _unbind_sandbox_template_binding_with(
            c, provider_id, engine_type, template_db_id, now_iso, created_by)


def reassign_runtime_binding(ids, keep_id: str) -> int:
    """历史绑定表（devops_agent_runtime_binding）里指向待回收 runtime 的行改指到 keep_id。

    本表归 mgmt；runtime 域的 refs_reconcile 只调本原语，不自己写 SQL（跨域写收口）。
    返回影响行数。
    """
    keys = [i for i in (ids or []) if i]
    if not keys:
        return 0
    ph = ",".join(["%s"] * len(keys))
    with db_registry.cursor("mgmt") as c:
        c.execute(f"UPDATE devops_agent_runtime_binding SET runtime_id=%s WHERE runtime_id IN ({ph})",
                  (keep_id, *keys))
        return int(c.rowcount or 0)


def purge_runtime_binding(ids) -> int:
    """删除历史绑定表里指向待回收 runtime 的行，返回删除行数（归 mgmt，同上）。"""
    keys = [i for i in (ids or []) if i]
    if not keys:
        return 0
    ph = ",".join(["%s"] * len(keys))
    with db_registry.cursor("mgmt") as c:
        c.execute(f"DELETE FROM devops_agent_runtime_binding WHERE runtime_id IN ({ph})", tuple(keys))
        return int(c.rowcount or 0)


def purge_outbound_ledger_before(cutoff: str) -> int:
    """删除 created_at 早于 cutoff 的记录（保留期清理），返回删除行数。"""
    return exec_any("outbound_ledger_purge_before", (cutoff,))


def delete_outbound_ledger_by_cid(provider: str, repo_key: str, content_type: str,
                                  content_id: str) -> int:
    """Issue #4965：按事件坐标删除代发台账命中行（owner 受控清除自循环标记用）。

    只删精确 (provider, repo_key, content_type, content_id) 一行/多行，不做范围清除。
    """
    return exec_any("outbound_ledger_delete_by_cid",
                    (provider, repo_key, content_type, content_id))


def outbound_ledger_has_edit(provider: str, repo_key: str, content_type: str,
                             content_id: str, content_hash: str) -> bool:
    """issue_edit 回声判定：ID（issue 编号，共享键）+ 指纹双命中才算命中。"""
    row = read_one_any("outbound_ledger_exists_edit",
                       (provider, repo_key, content_type, content_id, content_hash))
    return bool(row)


def outbound_ledger_has_within(provider: str, repo_key: str, content_type: str,
                               content_id: str, cutoff: str) -> bool:
    """issue_close / issue_meta 回声判定：编号命中 + 记录在时效窗口内（created_at>=cutoff）。"""
    row = read_one_any("outbound_ledger_exists_within",
                       (provider, repo_key, content_type, content_id, cutoff))
    return bool(row)


def outbound_ledger_has_id(provider: str, repo_key: str, content_type: str,
                           content_id: str) -> bool:
    """精确 ID 命中（评论/issue/PR 族的主判定）。"""
    row = read_one_any("outbound_ledger_exists_id",
                       (provider, repo_key, content_type, content_id))
    return bool(row)


def outbound_ledger_origin_task(provider: str, repo_key: str, content_type: str,
                                content_id: str) -> str:
    """取该代发内容由哪个任务创建（origin_task）；无行或旧台账空列返回空串。

    端到端全 AI：merge 端点用它判定「同任务自审自合」（自己建的 PR 不得自己合）。
    查无记录返回空串 = 存量/外部 PR，调用方按 fail-open + 告警处理，不做拦截。
    """
    row = read_one_any("outbound_ledger_origin_task",
                       (provider, repo_key, content_type, content_id))
    if not row:
        return ""
    return str(row[0] or "")


def outbound_ledger_session_touched_pr(provider: str, repo_key: str, origin_task: str,
                                       pr_number: str) -> bool:
    """同会话是否已成功写过该 PR（Issue #6911）。

    建 PR 行按 content_type=pr + content_id=PR 号命中；改 PR / PR 评论行按
    content_type=pr_write + issue_number=PR 号命中。Issue 号段的行不参与。
    origin_task 为空的历史行不计。
    """
    row = read_one_any("outbound_ledger_session_touched_pr",
                       (provider, repo_key, origin_task, pr_number, pr_number))
    return bool(row)


def outbound_ledger_row_by_hash(provider: str, content_hash: str, repo_key: str):
    """按内容指纹反查台账行 (content_id,)——仅供调用方做旁路核对告警，不参与拦截判定。

    返回原始行（无行 → None）：调用方原口径是 `if _row:` 再取值打日志，
    空 content_id 的行也会触发告警，这里保持同一形态。
    """
    return read_one_any("outbound_ledger_row_by_hash", (provider, content_hash, repo_key))


# ---------- 飞书通道列（runtime/im/channel_directory 调用） ----------
#
# channel_directory 原先每个站点都是「mgmt_lib 优先 + 本地兜底 SQL」：兜底侧只在
# 单库/视图期执行，却是跨域表引用的来源，且三库拓扑下进程库没有该表（无视图 → 1146）。
# 这里把兜底侧上移成 owner 域原语：SQL 只留 mgmt 一份，两条拓扑同一份语句。
# 写语义逐条照抄 channel_directory 原语句（datetime('now') / USER_ID>0 守卫 /
# app 级与 user 级清空的作用域 WHERE 都不改）。


def write_back_feishu_identity(user_id: Any, open_id: str, feishu_name: str = "",
                               app_id: str = "") -> None:
    """agent 引导回写飞书三列（FR-18.4：USER_ID 必须 >0，禁 0 占位行）。

    建行（INSERT OR IGNORE）+ 带 USER_ID>0 守卫的 UPDATE，同一事务；
    app_id 可为空串但由调用方显式传（app 级成对语义留在调用方）。
    """
    with _any_tx() as c:
        c.execute(_any_sql("um_insert_ignore_user"), (user_id,))
        c.execute(_any_sql("um_set_feishu_by_user"),
                  (open_id, feishu_name, app_id, user_id))


def feishu_open_id_by_user(user_id: Any) -> str:
    """按 user_id 取 open_id（空值/无行返回空串，与原 `row[0] if row else ''` 同口径）。"""
    row = read_one_any("um_feishu_open_id_by_user", (user_id,))
    return str(row[0] or "") if row else ""


def user_mapping_row_by_open_id(open_id: str) -> tuple | None:
    """open_id → (user_id, gitcode_user, feishu_name, gitcode_nickname)；无行返回 None。"""
    row = read_one_any("um_row_by_feishu_open_id", (open_id,))
    return tuple(row) if row else None


def feishu_open_id_by_platform_column(column: str, login: str) -> str:
    """um 名字域兜底（FR-CQ-1）：按平台列取 open_id；未登记列返回空串。

    未登记列（D39/S59 无 um 列平台）与「拼出空列名 → SQL 报错 → 整函数返回空」
    原口径一致，只补一条 debug 日志；查询异常同样返回空串（原实现吞掉）。
    """
    name = _UM_OPENID_COLUMN_QUERIES.get(column or "")
    if name is None:
        log.debug(f"feishu_open_id_by_platform_column: column not registered ({column!r})")
        return ""
    try:
        row = read_one_any(name, (login,))
    except Exception as exc:  # noqa: BLE001 - 原实现同样吞掉 SQL 错误并返回空串
        log.debug(f"feishu_open_id_by_platform_column: query failed ({name}): {exc}")
        return ""
    return str(row[0] or "") if row else ""


def feishu_name_by_platform_column(column: str, login: str) -> str:
    """um 平台列 → 飞书昵称（FR-17.1 分列查，防跨平台同名误命中）；未登记列返回空串。

    未登记列（D39/S59 无 um 列平台）与原「拼出空列名 → SQL 语法错 → 整函数返回空」
    同口径；查询异常同样返回空串（原实现吞掉）。空串的语义是「无昵称」，由调用方
    决定回退到平台用户名——本层不替调用方兜底文案。
    """
    name = _UM_FEISHU_NAME_COLUMN_QUERIES.get(column or "")
    if name is None:
        log.debug(f"feishu_name_by_platform_column: column not registered ({column!r})")
        return ""
    try:
        row = read_one_any(name, (login,))
    except Exception as exc:  # noqa: BLE001 - 原实现同样吞掉 SQL 错误并回退用户名
        log.debug(f"feishu_name_by_platform_column: query failed ({name}): {exc}")
        return ""
    return str(row[0] or "") if row else ""


def clear_feishu_by_app(app_id: str, updated_at: str = "") -> int:
    """app 释放：清空该 app 全部用户的飞书三列（WHERE app_id=? 作用域必须保留）。"""
    if not app_id:
        return 0
    from datetime import datetime

    return exec_any("um_clear_feishu_by_app",
                    (updated_at or datetime.now().isoformat(), app_id))


def clear_feishu_by_user(user_id: Any, updated_at: str = "") -> int:
    """user 级精确清空（FR-21.10：按 user_id，不按用户名扫列，防误清同名用户）。"""
    if not user_id:
        return 0
    from datetime import datetime

    return exec_any("um_clear_feishu_by_user",
                    (updated_at or datetime.now().isoformat(), user_id))


def set_gitcode_nickname_any(user_id: Any, nickname: str = "") -> None:
    """昵称更新：无行先建行（INSERT OR IGNORE）再写昵称，同一事务（原两语句同批口径）。"""
    with _any_tx() as c:
        c.execute(_any_sql("um_insert_ignore_user"), (user_id,))
        c.execute(_any_sql("um_set_nickname_by_user"), (nickname or "", user_id))


# ---------- 流水线场景 / 托管仓库（runtime 事件管道） ----------
#
# 原实现每个站点都是「mgmt_lib 优先 + 本地兜底 SQL」双份：lib 句柄只在独立拓扑下可用，
# 兜底 SQL 正是跨域表引用的来源，而三库拓扑下进程库根本没有这些表（无视图 → 1146）。
# SQL 上移到本域后调用方只剩业务规则，两条拓扑跑同一份语句（自有 DSN → mgmt 连接；
# 单库/测试 → 进程主库）。列序与调用方原查询逐字一致，按下标取值不用改。


def scene_nodes_any(repo_key: str, scene_id: str) -> Any | None:
    """场景节点 JSON（按仓库+场景，**不过滤 is_active**：QA skill 账面口径）。

    无行返回 None；行存在但 nodes_json 为空时返回空串（调用方 `or "[]"` 后同口径）。
    """
    row = read_one_any("scene_nodes_by_repo_scene", (repo_key, scene_id))
    return row[0] if row else None


def scene_nodes_row_by_id_any(row_id: int, cursor: Any = None) -> Any | None:
    """按行号取场景节点行 `(nodes_json,)`：无行返回 None（行存在但值为 NULL 时返回 `(None,)`）。

    对应 runtime `recovery._readd_scene_bindings` 的按 id 读节点。原实现是双份：
    `mgmt_lib(foreign_only=True).read_one("devops_pipeline_scene_b5cd89", ...)` 优先，
    不可用时（单库拓扑 / mgmt 进程内）在**调用方游标**上直发本表 —— 那句兜底 SQL 正是
    跨域表引用的来源，且三库拓扑下 runtime 进程库没有本表（视图 0 → 1146），加回引擎
    重建节点绑定会静默失败。语句上移后两条拓扑跑同一份 SQL。

    语义逐字照抄：
      - 只按主键定位，**不加 `is_active=1`**：解绑审计指向的场景可能已停用，多一个谓词
        等于改了命中集合；
      - 返回整行而不是首列，调用方要区分「无行」（标 rebound 跳过）与「行在、nodes_json
        为 NULL/空串」（按 `or "[]"` 兜成空节点表）；
      - `cursor` 语义见 `_same_domain_read_cursor`：同库时复用（保住调用方事务快照）。
    """
    with _same_domain_read_cursor(cursor) as c:
        c.execute(_any_sql("scene_nodes_by_id"), (row_id,))
        return c.fetchone()


def scene_nodes_write_by_id(nodes_json: str, now_iso: str, row_id: int,
                            cursor: Any = None) -> int:
    """按行号覆写场景节点，返回影响行数（0 = 该行不存在）。

    对应 runtime 引擎绑定维护（`recovery._readd_scene_bindings` /
    `engine_select.cleanup|remap_scene_engine_bindings`）原有的**本地兜底句**
    （按行号覆写节点 + 时间戳，语句见本域 `_ANY_QUERIES[...]`）：
    三个调用点都只在 `mgmt_lib(foreign_only=True)` 不可用时才走它（单库拓扑，或
    mgmt 进程内的同域写），而那一跳正是跨域表引用的来源，且三库拓扑下 runtime 进程库
    没有本表（视图 0 → 1146）。

    语义逐字照抄：
      - `updated_at` 写调用方算好的 `now_iso`（**不改成 NOW()**，两条后端口径一致）；
      - `WHERE id=?` 只命中一行，不改 `is_active` / 其它列，无行时返回 0（不插入）；
      - `nodes_json` 原样落库（空串就写空串，不兜 `[]`）。
    `cursor` 语义见 `_same_domain_write_cursor`：调用方与表同库时复用它、**提交责任仍在
    调用方**（调用点后续 `db.commit()` / `rollback()` 的语义不变）；真跨域才换本域连接。
    """
    with _same_domain_write_cursor(cursor) as c:
        cur = c.execute(_any_sql("scene_nodes_write_by_id"), (nodes_json, now_iso, row_id))
        changed = int(getattr(cur, "rowcount", 0) or 0)
        # Issue #3582 复审（#202444109 AC4）：按行号覆写节点后失效 pipeline 配置
        # 缓存。此处只有 row_id、无法定位 (scene_id, repo_key)，按安全兜底清空
        # 全部缓存（低频运维路径，代价可接受）。
        if changed:
            try:
                from src.domains.mgmt.pipeline_config import invalidate_scene_cache
                invalidate_scene_cache()
            except Exception as exc:  # Issue #3582: explicit trace, no silent swallow (ratchet)
                log.warning("scene_nodes_write_by_id invalidate_scene_cache failed: %s", exc)
        return changed


def list_pr_subscription_scenes_any(repo_key: str) -> list[tuple]:
    """启用了 PR 订阅且在用的场景 (scene_id, nodes_json, advanced_options)。"""
    return [tuple(r) for r in read_all_any("pr_subscription_scenes", (repo_key,))]


def scene_active_nodes_any(repo_key: str, scene_id: str) -> Any | None:
    """在用场景的 (scene_id, nodes_json)：无行或已停用返回 None（PR 重派判定用）。"""
    return read_one_any("scene_active_nodes_by_repo_scene", (repo_key, scene_id))


def scene_linked_repos_any(scene_id: str, repo_key: str) -> Any | None:
    """在用场景的 (linked_repos, advanced_options)：无行返回 None。"""
    return read_one_any("scene_linked_repos", (scene_id, repo_key))


def scene_linked_repos_rows_any(repo_key: str) -> list[Any]:
    """仓库下**所有在用场景**的 (linked_repos, advanced_options) 列表。

    与 `scene_linked_repos_any` 的差别：不限单个 scene_id、不取 LIMIT 1 —— A2A 关联仓
    信任域要把该仓库全部场景的关联列表都扫一遍，少一行就会漏判。
    """
    return list(read_all_any("scene_linked_repos_by_repo", (repo_key,)))


def scene_id_exists_any(scene_id: str, repo_key: str) -> str:
    """场景在该仓库下是否在用；命中返回 scene_id 原值，否则空串。"""
    row = read_one_any("scene_id_active_by_repo_scene", (scene_id, repo_key))
    return str(row[0] or "") if row else ""


def scene_created_by_any(scene_id: str, repo_key: str = "") -> str:
    """场景创建者（平台账号名）——交办刷新 Issue 场景时回填归属人用。

    优先本仓库行，其次 repo_key='' 的通用行；只认在用场景（is_active=1）。
    无行/空值返回空串（调用方据此保持 Issue 原归属人不变，不要写 0）。
    """
    if not scene_id:
        return ""
    for _key, _params in (("scene_created_by_by_repo", (scene_id, repo_key or "")),
                          ("scene_created_by_generic", (scene_id,))):
        try:
            row = read_one_any(_key, _params)
        except Exception:
            row = None
        if row and row[0]:
            return str(row[0])
    return ""


def scene_owner_uid_any(scene_id: str, repo_key: str = "") -> str:
    """Owning account id stored on the scene row (devops_pipeline_scene.user_id).

    Issue #4486: last-resort fallback for backfilling an issue owner when the
    scene creator has no platform account (template scenes are often created by
    a bot or an external account). Non user-scoped values (''/'0'/'none'/'null')
    return an empty string; callers must not write 0.
    """
    if not scene_id:
        return ""
    for _key, _params in (("scene_owner_uid_by_repo", (scene_id, repo_key or "")),
                          ("scene_owner_uid_generic", (scene_id,))):
        try:
            row = read_one_any(_key, _params)
        except Exception:
            row = None
        if row and row[0]:
            from src.kernel.user_ids import has_user_id
            if has_user_id(row[0]):
                return str(row[0]).strip()
    return ""


def scene_active_flags_any(scene_id: str, repo_key: str) -> list[Any]:
    """该场景行（含 repo_key='' 的通用行）的 is_active 列表；无行返回空列表。"""
    return list(read_all_any("scene_active_flags", (scene_id, repo_key or "")))


def count_active_scenes_any(repo_key: str) -> int:
    """该仓库下启用中的场景数（api 首次托管判定「是否已有默认场景」）。

    只数 `is_active=1`（停用行不算已存在，与原语句一致）；仓库无场景返回 0。
    """
    row = read_one_any("scene_active_count_by_repo", (repo_key,))
    return int(row[0] or 0) if row else 0


def set_scene_deploy_url_any(deploy_url: str, scene_id: str, repo_key: str) -> int:
    """登记场景部署地址（仅在用场景行），返回影响行数；0 行=场景不存在/已停用。"""
    return exec_any("scene_deploy_url_set", (deploy_url, scene_id, repo_key))


def repo_bot_username_any(repo_key: str) -> str:
    """仓库配置的非空 bot 用户名；无行/空值返回空串（回落到平台全局 bot）。

    token_resolver 的 `is_self_loop_actor` 原语句是无非空过滤的 `SELECT bot_username
    ... LIMIT 1` 且取到值后仍判真值（`if row and row[0]`）再比较——空串/NULL 两种情况
    都落到「不拦截」，与本函数口径等价，故复用不另立具名查询。
    """
    row = read_one_any("repo_bot_username", (repo_key,))
    return str(row[0] or "") if row else ""


def repo_org_id_any(repo_key: str) -> Any:
    """仓库所属组织 id；无行返回 None（调用方按 0/个人组织处理）。"""
    row = read_one_any("repo_org_id", (repo_key,))
    return row[0] if row else None


def set_repo_deploy_url_any(deploy_url: str, repo_key: str) -> int:
    """登记仓库部署地址，返回影响行数；0 行=仓库未托管（不写库）。"""
    return exec_any("repo_deploy_url_set", (deploy_url, repo_key))


# ---------- 存量场景绑定修复（Issue #541；api 一次性迁移） ----------
#
# 原实现把三张本域表的 SQL 写在 api/scene_binding_repair.py 里，用 api 进程主库游标执行。
# 三库拆分后 api 进程库没有 scene_market / devops_pipeline_scene / managed_repos（视图 0），
# 整个扫描被 except 吞掉 → 存量错误绑定永远修不掉（Issue #541 的修复停摆）。
# 这里只暴露「取候选行 / 取解析结果 / 条件改绑」四件事，匹配链规则留在调用方。

def repo_bound_scene_rows_any() -> list[tuple]:
    """所有已绑定默认场景的仓库 (repo_key, dev_scene) 行；空串绑定不计。"""
    return [tuple(r) for r in read_all_any("repo_bound_scene_rows", ())]


def scene_active_official_id_by_name_any(scene_name: str) -> str:
    """official 且启用中的场景 id；同名无启用行返回空串。"""
    row = read_one_any("scene_active_official_id_by_name", (scene_name,))
    return str(row[0] or "") if row else ""


def scene_copy_id_by_market_any(market_scene_id, repo_key: str) -> str:
    """仓库内该 market 模板副本的 scene_id（多副本取 updated_at 最新、同刻取大 id）。"""
    row = read_one_any("scene_copy_by_market_id", (market_scene_id, repo_key))
    return str(row[0] or "") if row else ""


def set_repo_dev_scene_cas_any(repo_key: str, old_scene: str, new_scene: str) -> int:
    """仅当 dev_scene 仍是旧值时才改绑（CAS），返回影响行数；并发已改走返回 0。"""
    return exec_any("repo_dev_scene_set_cas", (new_scene, repo_key, old_scene))


# ---------- 场景市场（scene_market / scene_skill_ref 归 mgmt；runtime 定时同步消费） ----------
#
# runtime 的场景同步原先为每个 mgmt 表各留一份"本地兜底 SQL"（mgmt_lib 无自有 DSN 时
# 返回 None），兜底 SQL 正是跨域表引用的来源。SQL 上移到本域后，调用方只剩业务规则，
# 两条拓扑跑同一份语句：自有 DSN → mgmt 连接；单库/测试 → 进程主库。


def official_scene_id_any(scene_name: str) -> Any | None:
    """按场景名取 official 模板的 id（无则 None）。"""
    row = read_one_any("scene_official_id_by_name", (scene_name,))
    return row[0] if row else None


def official_scene_row_any(scene_name: str) -> Any | None:
    """official 场景的 (id, version, content_hash, is_active)；列序与同步原查询一致。"""
    return read_one_any("scene_official_row_by_name", (scene_name,))


def list_official_scene_ids_names_any() -> list[Any]:
    """全部 official 场景的 (id, name)，供 stale 检测比对仓库清单。"""
    return read_all_any("scene_official_id_names", ())


def count_featured_official_scenes_any() -> int:
    """official 且启用中的精选场景数（精选初始化判断用）。"""
    row = read_one_any("scene_featured_official_count", ())
    return int(row[0] or 0) if row else 0


def mark_default_featured_any(names: list[str]) -> int:
    """把给定名字的 official 启用场景标记为精选（不动的行原样保留），返回影响行数。

    IN 列表长度由调用方给的名字数量决定，占位符在本域拼，表名/列名不来自外部。
    """
    clean = [str(n) for n in (names or []) if str(n or "").strip()]
    if not clean:
        return 0
    placeholders = ",".join("?" * len(clean))
    sql = (f"UPDATE scene_market SET is_featured=1, updated_at=datetime('now') "
           f"WHERE name IN ({placeholders}) AND source='official' AND is_active=1")
    with _any_tx() as c:
        c.execute(sql, tuple(clean))
        return int(getattr(c, "rowcount", 0) or 0)


def count_unresolved_scene_skill_ref(scene_id: int) -> int:
    """scene_skill_ref 中 skill_id<=0 的引用行数（mgmt 归属表的读原语，任意拓扑）。

    为什么需要它：`scene_skill_ref` 归属 mgmt（configs/table_ownership.json），
    runtime 进程直读会触发跨域读棘轮门禁（架构守护 A11）。runtime 侧的「绑定自愈」
    判定一律走本原语：三库拓扑经 mgmt lib，单库/测试拓扑回落进程主库。
    """
    with _any_cursor() as c:
        row = c.execute(
            "SELECT COUNT(*) FROM scene_skill_ref "
            "WHERE scene_id=? AND (skill_id IS NULL OR skill_id<=0)",
            (int(scene_id),)).fetchone()
    return int(row[0]) if row else 0


def replace_scene_skill_ref_any(scene_id: int, refs: list[dict[str, Any]]) -> dict[str, int]:
    """重建某场景的技能引用：同一事务里先删后插（`INSERT OR IGNORE` 幂等）。

    refs: [{"skill_id": int, "skill_name": str}]，列序与 runtime 原写语句一致。
    """
    with _any_tx() as c:
        c.execute("DELETE FROM scene_skill_ref WHERE scene_id=?", (int(scene_id),))
        deleted = int(getattr(c, "rowcount", 0) or 0)
        inserted = 0
        for r in refs or []:
            c.execute(
                "INSERT OR IGNORE INTO scene_skill_ref (scene_id, skill_id, skill_name) "
                "VALUES (?,?,?)",
                (int(scene_id), int(r.get("skill_id") or 0), str(r.get("skill_name") or "")))
            inserted += int(getattr(c, "rowcount", 0) or 0)
    return {"deleted": deleted, "inserted": inserted}


def upsert_scene_content_any(name: str, fields: dict[str, Any], source: str = "official") -> dict[str, Any]:
    """按 content_hash 幂等的场景内容写入（任意拓扑，可移植方言）。

    返回 {"action": inserted|updated|skipped|backfilled, "id": int|0, "old_version": str|None}。
    只写内容列：**绝不触碰** is_featured / like_count / source_user_id；UPDATE 时
    保留库内既有 is_active（admin 设置不被同步覆盖），INSERT 时按原实现落
    is_featured=0 / like_count=0 / source_user_id=0 / is_active=1。
    """
    payload = {_SCENE_FIELD_ALIASES.get(k, k): v for k, v in (fields or {}).items()}
    content_hash = payload.get("content_hash") or ""
    cols = [c for c in _SCENE_CONTENT_COLS if c in payload]
    with _any_tx() as c:
        c.execute("SELECT id, version, content_hash, is_active, tags, cat_l1_id, cat_l2_id, "
                  "category_id FROM scene_market WHERE name=? AND source=? LIMIT 1", (name, source))
        row = c.fetchone()
        if row:
            sid, old_version, old_hash, preserved_active, old_tags = (
                int(row[0]), row[1], (row[2] or ""), row[3], (row[4] or ""))
            old_l1, old_l2 = (row[5] if len(row) > 5 else 0), (row[6] if len(row) > 6 else 0)
            old_cat = row[7] if len(row) > 7 else 0
            if old_hash == content_hash:
                # Issue #3796：内容未变不等于分类可停更——只回填分类列，不动内容列
                backfill = _scene_category_backfill_cols(payload, old_cat, old_l1, old_l2)
                if not backfill:
                    return {"action": "skipped", "id": sid, "old_version": old_version}
                sets = ", ".join(f"{col}=?" for col in backfill)
                c.execute(f"UPDATE scene_market SET {sets}, updated_at=datetime('now') "
                          f"WHERE id=?", tuple(payload[col] for col in backfill) + (sid,))
                return {"action": "backfilled", "id": sid, "old_version": old_version,
                        "backfilled": backfill,
                        "changed": int(getattr(c, "rowcount", 0) or 0)}
            if not cols:
                return {"action": "skipped", "id": sid, "old_version": old_version}
            if "tags" in payload:
                # Issue #2761：同步写入只补 auto 标签，保留人工(manual)标签
                from src.kernel.tags import encode_tags, merge_tags  # noqa: PLC0415
                payload["tags"] = encode_tags(merge_tags(old_tags, payload["tags"]))
            if "cat_l1_id" in payload:
                # Issue #2761：一级未变且来源未给二级时保留旧二级（未命中不覆盖旧值）
                from src.kernel.category import sync_category_target  # noqa: PLC0415
                payload["cat_l1_id"], payload["cat_l2_id"] = sync_category_target(
                    payload.get("cat_l1_id"), payload.get("cat_l2_id"), old_l1, old_l2)
                if "cat_l2_id" not in cols:
                    cols.append("cat_l2_id")
            sets = ", ".join(f"{col}=?" for col in cols)
            # is_active 原样回写库内既有值（原 SQL 同样是 is_active=? 传 preserved_active，
            # 语义是"不改成 1"，admin 停用状态在同步后保持）
            active = preserved_active if preserved_active is not None else 1
            c.execute(f"UPDATE scene_market SET {sets}, is_active=?, updated_at=datetime('now') "
                      f"WHERE id=?", tuple(payload[col] for col in cols) + (active, sid))
            return {"action": "updated", "id": sid, "old_version": old_version}

        c.execute(
            "INSERT INTO scene_market "
            "(name, display_name, version, description, market_description, icon, obs_icon_key, "
            "category_id, cat_l1_id, cat_l2_id, is_featured, like_count, source, source_user_id, "
            "recommended_template, nodes_json, onboarding, tags, author, "
            "content_hash, preset_custom_fields, is_active, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,0,0,'official',0,?,?,?,?,?,?,?,1,datetime('now'),datetime('now'))",
            (name, payload.get("display_name", ""), payload.get("version", ""),
             payload.get("description", ""), payload.get("market_description", ""),
             "", "", payload.get("category_id", 0),
             payload.get("cat_l1_id", 0), payload.get("cat_l2_id", 0),
             payload.get("recommended_template", ""), payload.get("nodes_json", ""),
             payload.get("onboarding", ""), payload.get("tags", ""), payload.get("author", ""),
             content_hash, payload.get("preset_custom_fields", "")))
        return {"action": "inserted", "id": int(getattr(c, "lastrowid", 0) or 0),
                "old_version": None}


def set_scene_icon_any(scene_id: int, icon: str, obs_icon_key: str) -> int:
    """回写场景图标（icon 展示地址 + OBS key），按 id 定位，返回影响行数。"""
    return exec_any("scene_set_icon_by_id", (icon or "", obs_icon_key or "", int(scene_id)))


def mapping_user_id_by_column(column: str, value: str) -> Any:
    """按 unified_user_mapping 平台列取映射 user_id（无命中返回 None）。

    列名必须在 `_UM_COLUMN_QUERIES` 白名单内；未登记列抛 KeyError（调用方按原
    实现的 except 口径处理），保证 SQL 不因外部传入的列名变成任意拼接。
    """
    row = read_one_any(_UM_COLUMN_QUERIES[column or ""], (value,))
    return row[0] if row else None


def account_id_by_platform_login(provider: str, login: str) -> Any:
    """平台 login → grape 账号 id（status=1，login 大小写不敏感）；无命中 None。"""
    row = read_one_any("account_id_by_platform_login", (provider, login))
    return row[0] if row else None


def repo_user_id_by_platform_login(provider: str, login: str, repo_key: str,
                                   prefixed_repo_key: str) -> Any:
    """平台 login → 该仓库成员 user_id（三级回退末级）；无命中 None。"""
    row = read_one_any("repo_user_id_by_platform_login",
                       (provider, login, repo_key, prefixed_repo_key))
    return row[0] if row else None


def first_join_user_id_by_repo(repo_key: str, prefixed_repo_key: str) -> Any:
    """取仓库最早加入的成员 user_id（issue_creator 为空时的原逻辑）；无行 None。"""
    row = read_one_any("first_join_user_id_by_repo", (repo_key, prefixed_repo_key))
    return row[0] if row else None


def user_repo_keys_by_username(username: str) -> list[str]:
    """按注册名（大小写不敏感）取该用户已加入的仓库键（is_join=1）。"""
    return [r[0] for r in read_all_any("user_repo_keys_by_username", (username,))]


# ---------- 需求中心（runtime/issues_center）的外域读：仓库镜像 + 平台登录名 ----------
#
# 原实现每处都是「进程库直查 mgmt 表」：单库拓扑正常，三库拓扑下读到的是 runtime 进程库
# 里没有的表（1146）或另一份副本（静默数据分裂）。SQL 只留本域一份，两条拓扑同一语句。


def mapping_user_id_preferring_account(column: str, value: str) -> Any:
    """按 um 平台列取 user_id，优先「登录账号存在且启用」的映射行；无命中 None。

    与 `mapping_user_id_by_column` 的区别是那条 EXISTS 校验（issues_center 的优先链第一跳）；
    列名必须在本域 `_UM_ACCOUNT_COLUMN_QUERIES` 白名单内，未登记列抛 KeyError。
    """
    row = read_one_any(_UM_ACCOUNT_COLUMN_QUERIES[column or ""], (value,))
    return row[0] if row else None


def platform_login_by_user_id_any(user_id: Any) -> str:
    """按 user_id 取平台登录名（gitcode_user 优先、空则 github_login）；无行返回空串。

    列序/COALESCE/NULLIF 与原语句逐字一致；user_id 为空/0 时原 SQL 恒不命中，这里直接空串。
    """
    uid = str(user_id or "")
    if uid in ("", "0"):
        return ""
    row = read_one_any("um_platform_login_by_user", (uid,))
    return str(row[0] or "") if row else ""


def platform_login_by_user_id_any_read(user_id: Any) -> str:
    """平台登录名读取的只读免锁版本（请求读路径用，避免 db_lock 排队）。"""
    uid = str(user_id or "")
    if uid in ("", "0"):
        return ""
    row = read_one_any_read("um_platform_login_by_user", (uid,))
    return str(row[0] or "") if row else ""


def repo_key_exists_any(repo_key: str) -> str:
    """仓库是否在 managed_repos 登记；返回库里的 repo_key 原值，无行返回空串。"""
    if not repo_key:
        return ""
    row = read_one_any("repo_key_row", (repo_key,))
    return str(row[0] or "") if row else ""


# ---------- 待认领归属台账（Issue #6125）----------
#
# 归因两跳（身份域 → um provider 列）全 miss 时不再只留日志：台账留一行（累计 miss 次数 +
# 首末次时间），该登录名后续解析成功时认领并回填历史 `issue` 归属。实现在
# `src/domains/mgmt/user/attribution_pending.py`（SQL 登记在上方 `_ANY_QUERIES`，任意拓扑同一份）。
# 三个动作对 runtime 暴露为 public 原语；调用点（issues_center）在 db_lock 之外调用。


def upsert_attribution_pending(provider: str, platform_login: str, repo_key: str = "") -> None:
    """记一次归属 miss（唯一键 UPSERT 累计；台账不可用时静默降级）。"""
    from src.domains.mgmt.user.attribution_pending import (
        upsert_pending as _impl_upsert,
    )

    _impl_upsert(provider, platform_login, repo_key)


def claim_pending_by_login(provider: str, platform_login: str, user_id: Any) -> int:
    """该登录名解析成功后认领其未认领的 miss 行，返回影响行数。"""
    from src.domains.mgmt.user.attribution_pending import (
        claim_by_login as _impl_claim,
    )

    return _impl_claim(provider, platform_login, user_id)


def backfill_from_pending(user_id: Any, provider: str, platform_login: str,
                          limit: int = 100) -> int:
    """认领并回填该登录名的历史归属（每仓每批 ≤limit 行），返回回填的 issue 行数。"""
    from src.domains.mgmt.user.attribution_pending import (
        backfill_from_pending as _impl_backfill,
    )

    return _impl_backfill(user_id, provider, platform_login, limit)


def has_pending_attribution_any(provider: str, platform_login: str) -> bool:
    """该登录名是否还有未认领的 miss 行（解析成功后的回填开关）。"""
    from src.domains.mgmt.user.attribution_pending import (
        has_pending as _impl_has_pending,
    )

    return bool(_impl_has_pending(provider, platform_login))


def list_attribution_pending(provider: str = "", limit: int = 100) -> list[dict]:
    """台账可见面：按最后 miss 时间倒序列出（provider 为空 = 全量）。"""
    from src.domains.mgmt.user.attribution_pending import (
        list_pending as _impl_list,
    )

    return _impl_list(provider, limit)


def repo_registered_any(repo_key: str) -> bool:
    """仓库是否在 managed_repos 有行（A2A 真伪快判）。

    与 `repo_key_exists_any` 的差别：**空键也照查**——原语句是
    `SELECT 1 ... WHERE repo_key=?`，语义只判「有行」，不能因为键为空就短路
    （调用方据此决定是否走可达性回补录）。
    """
    return read_one_any("repo_registered_flag", (repo_key,)) is not None


def repo_owner_name_any(repo_key: str) -> Any | None:
    """仓库的 (repo_owner, repo_name)；无行返回 None（调用方自判空值再回落）。"""
    return read_one_any("repo_owner_name", (repo_key,))


def ensure_repo_row_any(repo_key: str, repo_owner: str, repo_name: str,
                        full_name: str = "") -> int:
    """任意拓扑幂等补录 managed_repos 最小行；返回 1=新建 / 0=已存在。

    与 `ensure_repo_row` 同口径，但连接自适应（自有 DSN → mgmt；单库 → 进程主库），
    供 runtime 进程在三库拓扑下补录（走独立连接而不是本地兜底 SQL）。
    """
    return exec_any("repo_insert_ignore",
                    (repo_key, repo_owner, repo_name,
                     full_name or f"{repo_owner}/{repo_name}"))


#: 仓库键 IN 查询的分块大小（MySQL/sqlite 占位符上限的保守值）。
_REPO_KEY_QUERY_CHUNK = 400


def repo_keys_existing_any(repo_keys: "list[str]") -> list[str]:
    """给定候选仓库键里已在 managed_repos 登记的那些（每块 `ORDER BY repo_key` 照抄）。

    候选集来自平台卡前缀（实际规模远小于分块上限，单块即与原 `IN (...) ORDER BY repo_key`
    逐字一致）；超过分块上限时按候选顺序逐块查询、块内有序拼接，避免撞参数上限。
    """
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    out: list[str] = []
    for start in range(0, len(keys), _REPO_KEY_QUERY_CHUNK):
        chunk = keys[start:start + _REPO_KEY_QUERY_CHUNK]
        ph = ",".join(["?"] * len(chunk))
        with _any_cursor() as c:
            c.execute(f"SELECT repo_key FROM managed_repos WHERE repo_key IN ({ph}) "
                      f"ORDER BY repo_key", tuple(chunk))
            out.extend(str(r[0]) for r in (c.fetchall() or []) if r and r[0])
    return out


def repo_bot_usernames_any(repo_keys: "list[str]") -> list[str]:
    """给定仓库键的**非空** bot 用户名（去重保序）。

    原调用点是一条 `repo_key IN (...) AND bot_username!=''` 取回后立刻转 set；
    这里按候选顺序分块查询、`dict.fromkeys` 去重——调用方只做成员判断，
    行序不影响语义。空候选集返回 `[]`（原语句会拼出 `IN ()` 语法错并被吞掉）。
    """
    keys = list(dict.fromkeys(str(k) for k in (repo_keys or []) if k))
    if not keys:
        return []
    out: list[str] = []
    for start in range(0, len(keys), _REPO_KEY_QUERY_CHUNK):
        chunk = keys[start:start + _REPO_KEY_QUERY_CHUNK]
        ph = ",".join(["?"] * len(chunk))
        with _any_cursor() as c:
            c.execute(_any_sql("repo_bot_usernames_in").format(ph=ph), tuple(chunk))
            out.extend(str(r[0]) for r in (c.fetchall() or []) if r and r[0])
    return list(dict.fromkeys(out))


def list_active_scene_nodes() -> list[Any]:
    """全部启用场景的 (id, nodes_json)，列序与引擎绑定维护的原查询一致。"""
    return read_all_any("active_scene_nodes", ())


def list_active_scene_bindings() -> list[Any]:
    """全部启用场景的 (id, repo_key, scene_id, nodes_json)（解绑审计用）。"""
    return read_all_any("active_scene_bindings", ())


def list_enabled_autopilot_engine_ids() -> list[Any]:
    """启用中的自动化任务 (id, name, engine_runtime_ids)（引擎解绑提示用）。"""
    return read_all_any("enabled_autopilot_engine_ids", ())


def list_autopilot_engine_ids_nonempty() -> list[Any]:
    """已声明引擎列表的任务 (id, engine_runtime_ids)（引擎 id 重映射用）。"""
    return read_all_any("autopilot_engine_ids_nonempty", ())


def set_autopilot_engine_ids_any(task_id: int, engine_runtime_ids_json: str,
                                commit: bool = True) -> int:
    """回写任务的引擎列表 JSON（任意拓扑；与 `set_autopilot_engine_ids` 同语义）。

    commit=False（QA CS5-16）：调用方事务内传入，写不自行提交（单库拓扑同连接
    并入调用方事务）；默认 True 自提交不变。
    """
    return exec_any("autopilot_engine_ids_set", (engine_runtime_ids_json, int(task_id)),
                    commit=commit)


# ---------- 渠道租约（grape_t_channel_lease 归 mgmt；runtime 的 IM 主从选举用） ----------

def acquire_channel_lease(lease_key: str, token: str, owner: str = "",
                          ttl_seconds: int = 60) -> bool:
    """抢占渠道租约（CAS + 过期回收），可重放。

    条件：租约为空、已过期，或本来就属于自己（同 token 重入）。
    行不存在时插入（并发插入由 lease_key 主键保证只有一方成功）。
    """
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    expires = (now + timedelta(seconds=int(ttl_seconds))).isoformat()
    stamp = now.isoformat()
    with _any_cursor(write=True) as c:
        # installation_id 必须一起落：IM 页的「已连接」按 installation_id 匹配租约行，
        # 只写 lease_key 会让拿到锁的渠道显示成「已配置 · 未连接」（历史行就地补写）。
        ctype, _sep, inst_id = lease_key.partition(":")
        cur = c.execute(
            "UPDATE grape_t_channel_lease SET lease_token=?, lease_owner=?, "
            "lease_expires_at=?, lease_acquired_at=IFNULL(lease_acquired_at, ?), updated_at=?, "
            "installation_id=CASE WHEN installation_id IS NULL OR installation_id='' "
            "THEN ? ELSE installation_id END "
            "WHERE lease_key=? AND (lease_token IS NULL OR lease_token=? "
            "OR lease_expires_at IS NULL OR lease_expires_at < ?)",
            (token, owner, expires, stamp, stamp, inst_id, lease_key, token, stamp))
        if int(getattr(cur, "rowcount", 0) or 0) > 0:
            return True
        try:
            c.execute(
                "INSERT INTO grape_t_channel_lease "
                "(lease_key, channel_type, installation_id, lease_token, lease_owner, "
                "lease_expires_at, lease_acquired_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (lease_key, ctype, inst_id, token, owner, expires, stamp, stamp))
            return True
        except Exception:  # noqa: BLE001 - 并发抢占时主键冲突即为失败
            return False


def release_channel_lease(lease_key: str, token: str) -> bool:
    """释放租约：仅当 token 匹配时清空（幂等：已释放则返回 False）。"""
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE grape_t_channel_lease SET lease_token=NULL, lease_owner=NULL, "
            "lease_expires_at=NULL, updated_at=datetime('now') "
            "WHERE lease_key=? AND lease_token=?", (lease_key, token))
        return int(getattr(cur, "rowcount", 0) or 0) > 0


def renew_channel_lease(lease_key: str, token: str, owner: str = "", ttl_seconds: int = 60,
                        expected_token: str | None = None) -> bool:
    """IM 渠道租约续约（CAS 语义，可重放）。

    仅当 `lease_token` 为空或等于 `expected_token` 时才写入，避免抢掉别人的租约。
    """
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    expires = (now + timedelta(seconds=int(ttl_seconds))).isoformat()
    stamp = now.isoformat()
    with _any_cursor(write=True) as c:
        if expected_token:
            cur = c.execute(
                "UPDATE grape_t_channel_lease SET lease_token=?, lease_owner=?, "
                "lease_expires_at=?, lease_acquired_at=IFNULL(lease_acquired_at, ?), updated_at=? "
                "WHERE lease_key=? AND (lease_token IS NULL OR lease_token=?)",
                (token, owner, expires, stamp, stamp, lease_key, expected_token))
        else:
            cur = c.execute(
                "UPDATE grape_t_channel_lease SET lease_token=?, lease_owner=?, "
                "lease_expires_at=?, lease_acquired_at=IFNULL(lease_acquired_at, ?), updated_at=? "
                "WHERE lease_key=? AND lease_token IS NULL",
                (token, owner, expires, stamp, stamp, lease_key))
        return int(getattr(cur, "rowcount", 0) or 0) > 0


# ---------- 事件动作过滤器（event_action_filter 归 mgmt） ----------

def add_event_action_filter_row(fields: dict, created_at: str) -> int:
    """新增动作过滤器行（列名 dynamic 由本域白名单收敛）；返回自增 id。"""
    data = dict(fields or {})
    data["created_at"] = created_at
    cols = list(data.keys())
    ph = ", ".join(["?"] * len(cols))
    with _any_cursor(write=True) as c:
        cur = c.execute(f"INSERT INTO event_action_filter ({', '.join(cols)}) VALUES ({ph})",
                        tuple(data[k] for k in cols))
        return int(getattr(cur, "lastrowid", 0) or 0)


def update_event_action_filter_row(rule_id: int, fields: dict, updated_at: str) -> int:
    """按 id 更新动作过滤器行（空 fields 直接返回 0）。"""
    data = dict(fields or {})
    if not data:
        return 0
    data["updated_at"] = updated_at
    sets = ", ".join(f"{k}=?" for k in data)
    params = list(data.values()) + [int(rule_id)]
    with _any_cursor(write=True) as c:
        cur = c.execute(f"UPDATE event_action_filter SET {sets} WHERE id=?", params)
        return int(getattr(cur, "rowcount", 0) or 0)


def delete_event_action_filter_row(rule_id: int) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute("DELETE FROM event_action_filter WHERE id=?", (int(rule_id),))
        return int(getattr(cur, "rowcount", 0) or 0)


#: 迁移期补列的列名白名单（探测到的列只用于在下面三条已登记语句里挑一条，绝不拼列名）。
_EVENT_ACTION_FILTER_OPTIONAL_COLUMNS: tuple[str, str] = ("block_changes", "vcs_source")


def _event_action_filter_query_name(columns) -> str:
    """按探测到的列集挑已登记语句：与原 api 侧 if/elif/else 三分支同口径。

    原实现的条件是 `has_block and has_vcs` → 全列；`has_block`（vcs 缺）→ 忽略 vcs；
    else（block 缺，无论 vcs 在不在）→ 两者都用常量空串。这里逐条照搬，不「改良」。
    """
    present = {str(name).lower() for name in (columns or ())}
    has_block = _EVENT_ACTION_FILTER_OPTIONAL_COLUMNS[0] in present
    has_vcs = _EVENT_ACTION_FILTER_OPTIONAL_COLUMNS[1] in present
    if has_block and has_vcs:
        return "event_action_filter_enabled"
    if has_block:
        return "event_action_filter_enabled_no_vcs"
    return "event_action_filter_enabled_legacy"


def event_action_filter_enabled_rows() -> list[Any]:
    """启用中的动作过滤器规则（8 列定序，按 priority, id 升序）。

    返回列序 = (event_type, action, allow, actor, require_changes, block_changes,
    handle_side_effect, vcs_source)，与改造前 api 侧三条 SELECT 逐字一致；缺列以空串
    占位（迁移期老库）。**不过滤 status / 任意软删列**：原 SQL 只有 `enabled=1`，
    `enabled=0` 的行照旧不出现、其余行照旧出现。查询失败直接上抛，由调用方降级。
    """
    with _any_cursor() as c:
        c.execute(_ANY_QUERIES["event_action_filter_columns"])
        columns = [d[0] for d in (c.description or [])]
        c.execute(_ANY_QUERIES[_event_action_filter_query_name(columns)])
        return list(c.fetchall() or [])


# ---------- 平台身份 → 账号（runtime 侧读 mgmt 身份的替身；单库回落进程库） ----------

def mapped_user_id(login: str, um_column: str = "gitcode_user") -> Any:
    """按平台登录名解析有效账号 id（unified_user_mapping → grape_accounts.status=1 校验）。

    无命中返回 0（与原 issue 建档 SQL 的 COALESCE(...,0) 口径一致）。
    """
    if not login:
        return 0
    col = "github_login" if um_column == "github_login" else "gitcode_user"
    sql = (f"SELECT m.user_id FROM unified_user_mapping m WHERE m.{col}=? "
           "AND m.user_id IS NOT NULL AND m.user_id NOT IN ('', '0') "
           "AND EXISTS (SELECT 1 FROM grape_accounts ga WHERE ga.id=m.user_id AND ga.status=1) "
           "ORDER BY m.user_id LIMIT 1")
    with _any_cursor() as c:
        c.execute(sql, (login,))
        row = c.fetchone()
    return row[0] if row else 0


def external_user_id(provider: str, external_id: str) -> Any:
    """按 (provider, external_id) 取账号 id（external_identities 归 mgmt）；无命中返回 None。"""
    if not provider or external_id in (None, ""):
        return None
    with _any_cursor() as c:
        c.execute("SELECT ei.grape_user_id FROM external_identities ei "
                  "WHERE ei.provider=? AND ei.status=1 AND ei.external_id=? LIMIT 1",
                  (provider, str(external_id)))
        row = c.fetchone()
    return row[0] if row else None


def external_user_id_by_login(provider: str, external_login: str) -> Any:
    """按 (provider, external_login) 取账号 id（external_identities 归 mgmt）；无命中返回 0。

    与 runtime/im/feishu_async 原来那句兜底 SQL 逐列逐字同口径：单列 `ei.grape_user_id`、
    `provider=?` 在前 `external_login=?` 在后、只认 `status=1`（status=4 的失效凭据不算）、
    `LIMIT 1` 取首行。未命中返回 **0**（不是 None）：调用点写的是 `if _uid:`，0 与空串
    等价；而原语句的 `row[0] if row else 0` 也返回 0，保持同一返回值域。

    空 provider / 空 login 直接返回 0 且不发查询（不存在 provider 为空的身份行，
    与同族 `external_user_id` 的入参守卫一致）。
    """
    if not provider or external_login in (None, ""):
        return 0
    row = read_one_any("external_user_id_by_external_login", (provider, str(external_login)))
    return row[0] if row else 0


# ---------- 迁移期批量回填（跨域 JOIN 的替代：先取本域映射，再交给各域回填） ----------

def repo_org_map() -> dict[str, str]:
    """有归属组织的仓库映射 {repo_key: org_id}（org_id 为空的行不返回）。"""
    with _any_cursor() as c:
        c.execute("SELECT repo_key, org_id FROM managed_repos WHERE org_id <> ''")
        return {r[0]: r[1] for r in (c.fetchall() or []) if r[0] and r[1]}


def skill_category_map() -> dict[str, int]:
    """技能分类 {slug: id}（skill_category 归本域）。"""
    with _any_cursor() as c:
        c.execute("SELECT slug, id FROM skill_category WHERE slug IS NOT NULL AND slug != ''")
        return {r[0]: int(r[1]) for r in (c.fetchall() or []) if r[0]}


def skill_category_active_map() -> dict[str, int]:
    """**启用中**的技能分类 {slug: id}（`skill_category` 归本域）。

    唯一调用方：`runtime/storage/skill_sync` 的官方技能同步（每 30 分钟一轮）。
    与 `skill_category_map()` 的区别只在过滤口径：保留原语句的 `is_active=1`，
    停用分类不参与新技能的 category_id 归属（原实现的特殊口径，不能顺手并表）。
    列序 `(slug, id)` 与原语句逐字一致；取不到行时返回空 dict。
    """
    with _any_cursor() as c:
        c.execute(_ANY_QUERIES["skill_category_active_ids"])
        return {r[0]: int(r[1]) for r in (c.fetchall() or [])}


#: 跟随 repo_key 的 mgmt 表（固定白名单：不接受调用方传表名）
_ORG_BACKFILL_TABLES = ("devops_pipeline_scene", "agent_shared_knowledge")


def backfill_org_id_by_repo(mapping: dict) -> dict[str, int]:
    """按 repo_key→org_id 映射回填本域表的空 org_id（逐仓库 UPDATE，幂等）。

    替代原来的 `UPDATE <表> SET org_id=(SELECT ... FROM managed_repos ...) WHERE repo_key IN (...)`
    跨域关联子查询：映射由本域取，回填落在各自 owner 库。

    Issue #5485：只写 `org_id` 归属列，**不得触碰 scene_type 等类型列**。组织场景
    的类型判定由 `scene_type='org'`/模板来源决定，回填不能把普通场景升级为组织场景。
    """
    out: dict[str, int] = {}
    if not mapping:
        return out
    with _any_tx() as c:
        for tbl in _ORG_BACKFILL_TABLES:
            n = 0
            for rk, org in mapping.items():
                cur = c.execute(
                    f"UPDATE {tbl} SET org_id=? WHERE repo_key=? AND (org_id='' OR org_id IS NULL)",
                    (org, rk))
                n += int(getattr(cur, "rowcount", 0) or 0)
            out[tbl] = n
    return out


# ---------- 巡检（api/patrol.py）：仓库归属 + findings 落库（表归 mgmt） ----------

def managed_repo_host_user(repo_key: str) -> str:
    """仓库的 host_user_id（无行/空值返回空串）。"""
    with _any_cursor() as c:
        c.execute("SELECT host_user_id FROM managed_repos WHERE repo_key=?", (repo_key,))
        row = c.fetchone()
    return str(row[0]) if row and row[0] else ""


def user_can_manage_repo(user_id: Any, repo_key: str) -> bool:
    """该用户是否是仓库的**管理方**（托管人 host_user_id 或 user_repos.is_admin=1）。

    与 `user_can_access_repo` 的区别：能看见仓库（含外部 issue 提报者）不等于能读
    任务日志/代码 diff。runtime 读任务日志用它做 fail-closed 判据。
    """
    uid = str(user_id or "").strip()
    if not uid or not repo_key:
        return False
    try:
        host = managed_repo_host_user(repo_key)
        if host and host == uid:
            return True
        with _any_cursor() as c:
            c.execute("SELECT 1 FROM user_repos WHERE repo_key=? AND user_id=? "
                      "AND is_admin=1 LIMIT 1", (repo_key, uid))
            return bool(c.fetchone())
    except Exception as e:  # noqa: BLE001 - 判定不出按无权（fail-closed）
        log.warning(f"user_can_manage_repo failed user={uid} repo={repo_key}: {e}")
        return False


def repo_admin_user_id(repo_key: str):
    """仓库的首个管理员 user_id（按 created_at 最早）；无则返回 0。"""
    with _any_cursor() as c:
        c.execute("SELECT user_id FROM user_repos WHERE repo_key=? AND is_admin=1 "
                  "ORDER BY created_at LIMIT 1", (repo_key,))
        row = c.fetchone()
    return row[0] if row and row[0] else 0


def patrol_findings_known() -> set:
    """已落库的 (kind, task_id) 集合（audit 重扫的短路集）。"""
    with _any_cursor() as c:
        c.execute("SELECT kind, task_id FROM grape_t_patrol_findings WHERE task_id != ''")
        return {(r[0], r[1]) for r in (c.fetchall() or [])}


def patrol_findings_known_episodes() -> dict:
    """已落库 `broken_chain` finding 的 ``(kind, task_id) -> {episode}``（Issue #5453）。

    episode 口径与 ``patrol.notify_patrol_findings`` 一致：detail.completed_at，
    缺失回退 task_id。供断链/未交接检测判断「同任务是否已是同一停滞期」——
    同名任务在恢复后再次停滞（completed_at 变化）视为新 episode，需重新提醒。
    读失败返回空 dict（调用方按原 (kind, task_id) 短路，保持旧行为）。
    """
    import json
    out: dict = {}
    try:
        with _any_cursor() as c:
            c.execute("SELECT kind, task_id, detail FROM grape_t_patrol_findings "
                      "WHERE kind='broken_chain' AND task_id != ''")
            rows = c.fetchall() or []
    except Exception as e:  # noqa: BLE001 - 读失败保持旧短路语义
        import logging
        logging.getLogger(__name__).warning(
            "patrol_findings_known_episodes failed: %s", e)
        return out
    for kind, task_id, detail in rows:
        try:
            d = json.loads(detail or "{}")
        except Exception:  # noqa: BLE001 - 历史脏 JSON 按无 episode
            d = {}
        ep = str((d or {}).get("completed_at") or task_id or "")
        if not ep:
            continue
        out.setdefault((kind, task_id), set()).add(ep)
    return out


_PATROL_FINDING_INSERT_SQL = (
    "INSERT OR IGNORE INTO grape_t_patrol_findings "
    "(id, kind, task_id, event_seq, repo_key, issue_id, owner, detail, suggestion, "
    "status, action_meta, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)")


def patrol_findings_insert_many(rows: list, chunk: int = 500) -> int:
    """攒批 executemany + 每块单次提交；单块失败吞掉其余块照常（返回真实插入数）。"""
    inserted = 0
    if not rows:
        return 0
    with _any_cursor(write=True) as c:
        for i in range(0, len(rows), chunk):
            try:
                c.executemany(_PATROL_FINDING_INSERT_SQL, rows[i:i + chunk])
                inserted += int(getattr(c, "rowcount", 0) or 0)
            except Exception as exc:  # noqa: BLE001 - S5 口径：单块丢失，其余照常
                log.warning(f"patrol findings batch insert failed (chunk {i // chunk}): {exc}")
    return inserted


def patrol_findings_insert_one(row: tuple) -> bool:
    """插一条 finding（UNIQUE + OR IGNORE 幂等）；返回是否真插入。"""
    with _any_cursor(write=True) as c:
        cur = c.execute(_PATROL_FINDING_INSERT_SQL, row)
        return int(getattr(cur, "rowcount", 0) or 0) == 1


def patrol_findings_delete_terminal(statuses, cutoff_iso: str) -> int:
    """按保留期清理终态 finding（status IN 列表 + updated_at 早于 cutoff）。"""
    _statuses = tuple(statuses or ())
    if not _statuses:
        return 0
    _ph = ",".join(["?"] * len(_statuses))
    with _any_cursor(write=True) as c:
        cur = c.execute(
            f"DELETE FROM grape_t_patrol_findings WHERE status IN ({_ph}) "
            "AND updated_at != '' AND updated_at < ?", (*_statuses, cutoff_iso))
        return int(getattr(cur, "rowcount", 0) or 0)


# ---------- 巡检补偿责任链原语（api/patrol_compensate.py 的六个站点） ----------
# 补偿器原先用进程库 `db` + `db_lock` 直读/直写本域表；三库独立后进程库里没有这张表
# （无跨库视图 → 1146），且 `db_lock` 只能序列化同进程线程，跨进程抢占不再成立。
# 语句上移本域后：自有 DSN → mgmt 连接（语句级原子），单库/测试 → 进程主库 + db_lock。
# 列序与补偿模块原查询逐字一致，调用方按下标解包不用改。

def patrol_finding_row(fid: str):
    """单条 finding 的 (id, kind, task_id, repo_key, issue_id, status)；无行返回 None。"""
    return read_one_any("patrol_finding_row", (fid,))


def patrol_finding_mark(fid: str, status: str, note: str, now_iso: str,
                        limit: int = 2000) -> None:
    """回写 finding 状态，并把 note 追加进 action_meta（读-改-写在同一事务内）。

    仓库规范：禁止在 SQL 里做条件拼接（MySQL 默认 sql_mode 下 `||` 是逻辑 OR，
    会静默把回执写成 '0'/'1'）——先读现值、Python 拼接、普通 UPDATE。合并与截断
    口径与原补偿模块 `db_lock` 段一致：空现值取 note 本身，超过 2000 字符截断。
    """
    with _any_tx() as c:
        c.execute(_any_sql("patrol_finding_meta"), (fid,))
        row = c.fetchone()
        merged = (row[0] or "") if row else ""
        merged = (merged + " | " + note) if merged else note
        c.execute(_any_sql("patrol_finding_set"), (status, merged[:limit], now_iso, fid))


def patrol_finding_claim(fid: str, now_iso: str) -> bool:
    """原子抢占 open→claiming；返回是否抢到（= 原实现 rowcount==1 的判据）。"""
    return exec_any("patrol_finding_claim", (now_iso, fid)) == 1


def patrol_reclaim_stale_claimings(lease_iso: str, note: str = "claiming 租约超时回收",
                                  limit: int = 2000) -> int:
    """把租约超窗（或 updated_at 为空）的 claiming 回收为 open，返回回收条数。

    先扫后写在同一事务内完成（自有 DSN 真事务 / 单库 db_lock），与补偿模块原
    「持锁扫 + 逐行回写 + 末尾一次 commit」等价；重试幂等（已回收的行不再是 claiming）。
    """
    recycled = 0
    with _any_tx() as c:
        c.execute(_any_sql("patrol_findings_stale_claiming"), (lease_iso,))
        for (fid, meta) in list(c.fetchall() or []):
            c.execute(_any_sql("patrol_finding_reopen"),
                      (((meta or "") + " | " + note)[:limit], fid))
            recycled += 1
    return recycled


def patrol_open_finding_ids(cutoff_iso: str, limit: int = 20) -> list:
    """按 created_at FIFO 捞本批待补偿的 finding id（冷却窗外的失败 + 从未尝试的）。

    id 是 UUID，按 id 排序等于随机挑，因此 ORDER BY created_at 是口径的一部分
    （冷却谓词 `action_meta=''` 让首轮 finding 不受冷却限制）。
    """
    return [r[0] for r in read_all_any("patrol_findings_open_ids", (cutoff_iso, limit))]


# ---------- 看板/报表读（insight dashboard 用；表归 mgmt） ----------

def account_name_rows_by_ids(ids, cursor: Any = None) -> list[tuple]:
    """批量取账号行 (id, username)（分块 500/批）。

    只取账号域的用户名（平台无关），不含口令/状态列；`?` 占位符，无排序 ——
    行序与原语句一致（原语句本无 ORDER BY，映射是字典语义）。
    """
    todo = [str(u) for u in (ids or []) if u]
    out: list[tuple] = []
    for i in range(0, len(todo), 500):
        part = todo[i:i + 500]
        ph = ",".join(["?"] * len(part))
        with _owner_cursor(cursor) as c:
            c.execute(f"SELECT id, username FROM grape_accounts WHERE id IN ({ph})", tuple(part))
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def account_names_by_ids(ids) -> dict:
    """批量取账号显示名 {id: username}（分块，500/批）。"""
    out: dict = {}
    for uid, name in account_name_rows_by_ids(ids):
        if name:
            out[uid] = name
    return out


def scene_display_name_rows(scene_ids, cursor: Any = None) -> list[tuple]:
    """批量取场景展示名行 (scene_id, display_name)（分块 500/批）。

    `display_name` 为 NULL **或空串**都回退 `name`；两者都空返回空串 ——
    回退与去重口径（同一 scene_id 首行优先）留在调用方，这里只负责取数。
    NULLIF 两条后端语义一致（不用 MySQL 专有语法）。
    """
    todo = sorted({str(s) for s in (scene_ids or []) if s})
    out: list[tuple] = []
    for i in range(0, len(todo), 500):
        part = todo[i:i + 500]
        ph = ",".join(["?"] * len(part))
        with _owner_cursor(cursor) as c:
            c.execute(
                "SELECT scene_id, COALESCE(NULLIF(display_name,''), NULLIF(name,''))"
                f" FROM devops_pipeline_scene WHERE scene_id IN ({ph})", tuple(part))
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def repo_key_in_candidates(repo_keys) -> str:
    """在候选里找出真实存在的 managed_repos.repo_key（无命中返回空串）。"""
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return ""
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(f"SELECT repo_key FROM managed_repos WHERE repo_key IN ({ph}) LIMIT 1", keys)
        row = c.fetchone()
    return (row[0] if row else "") or ""


def pipeline_scene_advanced_options(scene_id, repo_keys) -> str:
    """场景的 advanced_options 原文（JSON 串，解析归调用方）；无行返回空串。"""
    keys = [str(k) for k in (repo_keys or []) if k]
    if not scene_id or not keys:
        return ""
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(
            "SELECT advanced_options FROM devops_pipeline_scene "
            f"WHERE scene_id=? AND repo_key IN ({ph}) AND is_active=1 LIMIT 1",
            [scene_id] + keys)
        row = c.fetchone()
    return (row[0] if row and row[0] else "") or ""


# ---------- API 令牌表（session_api_tokens / api_tokens 归 mgmt；auth_sdk 在 kernel 层调用） ----------
#
# 为什么在 mgmt：两张表在三库拓扑里落在 mgmt 库，而签发/校验逻辑是 kernel 的共享能力，
# 由 api / mgmt / runtime 三个进程共同调用 —— 跨域时连接必须走本域（自有 DSN 或单库回落）。

def _is_unique_conflict(exc: BaseException) -> bool:
    """跨方言识别唯一键冲突：SQLite `UNIQUE constraint failed` / MySQL `1062 Duplicate entry`。

    只在 `session_token_insert` / `session_token_rotate` 的降级路径上用：本仓库**不主张**
    `session_key` 唯一（原设计允许多枚并存），但部署侧可能存在手工建的 `uniq_session_key`
    （实测 <db_alt> 有、<db_mgmt> 没有），此时裸 INSERT 会撞键。
    撞了就就地覆盖那一行；没撞就保留多行 —— 不把某一部署的物理约束写成代码语义。
    """
    if type(exc).__name__ != "IntegrityError":
        return False
    text = str(exc).lower()
    return "unique" in text or "duplicate entry" in text or "1062" in text


def session_token_insert(session_key: str, repo_key: str, agent_type: str, user_id,
                         token_sha256: str, expires_at: int, kind: str | None = None) -> int:
    """写入一条会话 token；返回该行 id。

    kind=None 为 worker/tk_，'takeover' 为接管。

    语义：**同一 session_key 允许多枚并存**（原设计 —— 建表只有 id 主键，历史原语
    `session_token_set_expiry` / `session_token_shrink_active` / `session_token_delete_by_session`
    全是按 key 批量操作；索引 `ix_sat_kind_key(kind, session_key)` 也是非唯一的）。
    所以这里先裸 INSERT：无唯一索引的库（如 <db_mgmt>）会得到多行，各枚各自有效。

    唯一例外：部署侧可能手工建了 `uniq_session_key`（实测 <db_mgmt> / <db_alt>
    有），此时 INSERT 会抛唯一键冲突 —— 就地 UPDATE 该行并返回它的 id，调用方语义不变。
    这是**兼容既有可能存在的物理约束**，不是把单行当成契约。

    历史坑（别退回 UPDATE-then-INSERT 那种判存在性写法）：MySQL 的 affected-rows 计的是
    「实际改变的行数」，同值重写为 0 → 被判成「未命中」再 INSERT → 1062 复现；
    SQLite 计「匹配行数」，单测永远绿。要么裸 INSERT，要么按主键/唯一键判。
    """
    _cols = "session_key, repo_key, agent_type, user_id, token_sha256, expires_at"
    _vals = "?,?,?,?,?,?"
    _params = [session_key, repo_key, agent_type, user_id, token_sha256, int(expires_at)]
    # 降级覆盖必须把 revoked_at 归零：否则上一枚被撤销/轮换作废的行会被继承成
    # 「新凭据仍带撤销标记」—— 能鉴权但永远不进滑动续期（QA 规则外 F-1）。
    _sets = ("repo_key=?, agent_type=?, user_id=?, token_sha256=?, expires_at=?, "
             "revoked_at=?")
    _set_params = [repo_key, agent_type, user_id, token_sha256, int(expires_at), 0]
    if kind:
        _cols += ", kind"
        _vals += ",?"
        _params.append(kind)
        _sets += ", kind=?"
        _set_params.append(kind)
    with _any_cursor(write=True) as c:
        try:
            c.execute(f"INSERT INTO session_api_tokens ({_cols}) VALUES ({_vals})", tuple(_params))
        except Exception as exc:  # noqa: BLE001 —— 只处理唯一键冲突，其余原样抛
            if not _is_unique_conflict(exc):
                raise
            c.execute(f"UPDATE session_api_tokens SET {_sets} WHERE session_key=?",
                      tuple(_set_params + [session_key]))
        row = c.execute(
            "SELECT id FROM session_api_tokens WHERE session_key=? AND token_sha256=? "
            "ORDER BY id DESC", (session_key, token_sha256)).fetchone()
        return int((row[0] if row else 0) or 0)



def session_token_by_sha(token_sha256: str, kind: str | None = None) -> tuple | None:
    """按 sha256 取会话 token 行 (id, session_key, repo_key, agent_type, user_id, expires_at)。

    kind 非空时追加 `kind=?` 过滤（worker 的 tk_ 与接管的 tko_ 互不通用）。
    """
    with _any_cursor() as c:
        if kind:
            c.execute(
                "SELECT id, session_key, repo_key, agent_type, user_id, expires_at "
                "FROM session_api_tokens WHERE token_sha256=? AND kind=?", (token_sha256, kind))
        else:
            c.execute(
                "SELECT id, session_key, repo_key, agent_type, user_id, expires_at "
                "FROM session_api_tokens WHERE token_sha256=?", (token_sha256,))
        return c.fetchone()


def session_token_delete_by_sha(token_sha256: str) -> int:
    """按 sha256 删除单枚会话 token（泄漏即吊销，Issue #6562）；返回影响行数。

    与 ``session_token_delete_by_session`` 的区别：只作废被泄漏的那一枚，不连带
    同会话其它仍在使用的 token（例如并发执行的兄弟实例）。
    """
    with _any_cursor(write=True) as c:
        cur = c.execute("DELETE FROM session_api_tokens WHERE token_sha256=?",
                        (str(token_sha256 or ""),))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_audit_append(event: str, session_key: str, *,
                               token_sha_prefix: str = "",
                               actor: str = "",
                               detail: str = "") -> None:
    """会话令牌生命周期审计 → 通用 `audit_logs`（哈希链，Issue #6562）。

    不另建专表：平台已有「event_type + detail + 哈希链」的通用审计流水，令牌事件
    只是其中一类。同一张表的好处是安全审计一个入口检索全部动作、且天然带防篡改链。
    best-effort：异常由调用方兜，不反噬签发/续期/吊销。
    """
    log_audit(
        f"session_token_{str(event or 'unknown')[:16]}",
        detail={
            "session_key": str(session_key or "")[:191],
            "token_sha_prefix": str(token_sha_prefix or "")[:24],
            "actor": str(actor or "")[:64],
            "note": str(detail or "")[:2000],
        },
    )


def session_token_repo_by_session(session_key: str, kind: str = "session") -> str:
    """按 session_key 取该会话绑定的仓库键；查无此行返回空串。

    Issue #4430/A9：一次性券行只记录签发目标仓（可能是场景关联仓），代理需还原
    原会话仓做关联仓作用域判定。同一 session_key 允许多枚并存，取最新一枚。
    """
    key = str(session_key or "").strip()
    if not key:
        return ""
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key FROM session_api_tokens "
            "WHERE session_key=? AND kind=? ORDER BY id DESC LIMIT 1",
            (key, kind))
        row = c.fetchone()
    return str((row[0] if row else "") or "")


def session_token_set_expiry(session_key: str, expires_at: int) -> int:
    """把某会话的全部 token 有效期改写（延迟吊销用）；返回影响行数。"""
    with _any_cursor(write=True) as c:
        cur = c.execute("UPDATE session_api_tokens SET expires_at=? WHERE session_key=?",
                        (int(expires_at), session_key))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_mark_revoked(session_key: str, revoked_at: int) -> int:
    """显式打撤销标记（epoch 秒），配合 set_expiry 缩短到期时间；返回影响行数。

    Issue #6562 QA O-1：只有 expires_at 时，滑动续期无法区分「快过期」和「已撤销」。
    """
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE session_api_tokens SET revoked_at=? WHERE session_key=?",
            (int(revoked_at), session_key))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_extend_active(session_key: str, expires_at: int,
                                now: int | None = None) -> int:
    """滑动续期：只延长**未撤销且尚未过期**的行；返回影响行数。

    Issue #6562 QA F1：续期不是复活手段。已过期（或轮换时被缩短到 now）的行
    即使 revoked_at=0 也不能被推回未来，否则「旧值立即失效」的语义会被续期撤销。
    """
    _now = int(now) if now is not None else int(time.time())
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE session_api_tokens SET expires_at=? "
            "WHERE session_key=? AND COALESCE(revoked_at, 0)=0 "
            "AND CAST(expires_at AS INTEGER) > ?",
            (int(expires_at), session_key, _now))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_list_expiring_for_keys(keys, threshold: int,
                                         now: int | None = None) -> list[tuple]:
    """按给定 session_key 集合取即将到期的会话 token（滑动续期用）。

    Issue #6562 QA O-2：全局按 expires_at 排序 + LIMIT 会被「已结束但未 purge」的
    令牌占住队首；先与运行集合求交再截断，才不会把运行中的长任务饿死。
    调用方负责分块（每块 ≤200，避开 SQL 变量上限）。
    """
    _keys = [str(k) for k in (keys or []) if k]
    if not _keys:
        return []
    _ph = ",".join("?" * len(_keys))
    with _any_cursor() as c:
        cur = c.execute(
            "SELECT session_key, expires_at FROM session_api_tokens "
            "WHERE kind='session' AND session_key IN (" + _ph + ") "
            "AND CAST(expires_at AS INTEGER) <= ? AND CAST(expires_at AS INTEGER) > ? "
            "AND COALESCE(revoked_at, 0)=0 "
            "ORDER BY CAST(expires_at AS INTEGER) ASC",
            tuple(_keys) + (int(threshold), int(now) if now is not None else int(time.time())))
        return list(cur.fetchall() or [])


def session_token_list_expiring(threshold: int, limit: int = 2000) -> list[tuple]:
    """列出即将到期的会话 token：``[(session_key, expires_at)]``，按到期时间升序。

    只服务滑动续期（Issue #6562）：按 task id 取运行中任务再逐条续期，在并发任务
    超过 limit 时永远只续最老的 500 条、后面的会自然过期；按到期时间取则天然轮转
    （续过的会跳到队尾）。
    """
    with _any_cursor() as c:
        cur = c.execute(
            "SELECT session_key, expires_at FROM session_api_tokens "
            "WHERE kind='session' AND CAST(expires_at AS INTEGER) <= ? "
            "ORDER BY CAST(expires_at AS INTEGER) ASC LIMIT ?",
            (int(threshold), int(limit)))
        return list(cur.fetchall() or [])


def session_token_set_expiry_by_prefix(prefix: str, expires_at: int) -> int:
    """把 `session_key` 以 prefix 开头的全部 token 有效期改写（按前缀批量吊销）；返回影响行数。

    Issue #4430：一次性 git 券行落在独立命名空间
    ``gitcredential:<原会话键>:<随机>``，只按精确 session_key 吊销命中不了。任务终态
    按 ``gitcredential:<原会话键>:`` 前缀批量作废，券不再在会话结束后继续可用。

    LIKE 通配符必须转义（前缀里的 ``%``/``_``/``!`` 不能当通配），用 `!` 作 ESCAPE
    字符 —— 不能选反斜杠：SQLite 不解释字符串里的反斜杠转义，反斜杠 ESCAPE
    会被判成两个字符而报错，`!` 在 SQLite/MySQL 语义一致。
    """
    pattern = (prefix.replace("!", "!!")
                     .replace("%", "!%")
                     .replace("_", "!_")) + "%"
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE session_api_tokens SET expires_at=? "
            "WHERE session_key LIKE ? ESCAPE '!'",
            (int(expires_at), pattern))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_shrink_active(session_key: str, expires_at: int, now: int) -> int:
    """只提前作废仍有效的旧 token（已过期的保持原样，交给 purge）；返回影响行数。"""
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE session_api_tokens SET expires_at=? "
            "WHERE session_key=? AND CAST(expires_at AS INTEGER) > ?",
            (int(expires_at), session_key, int(now)))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_delete_expired(now: int) -> int:
    """清理过期会话 token；返回删除行数。"""
    with _any_cursor(write=True) as c:
        cur = c.execute("DELETE FROM session_api_tokens WHERE CAST(expires_at AS INTEGER) <= ?",
                        (int(now),))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_delete_by_session(session_key: str, kind: str | None = None) -> int:
    """按 session_key（可选 kind）立即删除（接管 token 的 finish/abort）；返回删除行数。"""
    with _any_cursor(write=True) as c:
        if kind:
            cur = c.execute("DELETE FROM session_api_tokens WHERE session_key=? AND kind=?",
                            (session_key, kind))
        else:
            cur = c.execute("DELETE FROM session_api_tokens WHERE session_key=?", (session_key,))
        _n = int(getattr(cur, "rowcount", 0) or 0)
    if _n:
        try:
            session_token_audit_append("revoke", session_key,
                                       detail=f"rows={_n} kind={kind or 'all'} source=delete_by_session")
        except Exception:
            pass  # 审计不得反噬吊销
    return _n


def session_token_renew(session_key: str, kind: str, expires_at: int) -> int:
    """续期（仅当当前有效期早于目标值）；返回影响行数。"""
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE session_api_tokens SET expires_at=? "
            "WHERE session_key=? AND kind=? AND expires_at < ?",
            (int(expires_at), session_key, kind, int(expires_at)))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_rotate(session_key: str, repo_key: str, agent_type: str, user_id,
                         token_sha256: str, expires_at: int, now: int) -> None:
    """轮换：作废仍有效的旧 token + 插入新 token（**同一事务**）。

    原语义（本函数自古如此，2026-11-21 曾被我误改成无条件 upsert，已还原）：
    · 按 session_key 批量把「仍有效」的旧行 expires_at 改写成 now —— 多枚并存时全部作废；
    · 然后裸 INSERT 新行 —— 无唯一索引的库上就是新增一枚（原设计）。
    唯一例外仍是部署侧手工的 `uniq_session_key`：INSERT 撞键时降级为就地覆盖该行。

    注意跨域边界：调用方若还要回写别的域（如 agent_tasks.env_extra）的快照，
    那一步已不在本事务内 —— 顺序上必须先完成本原语（新 token 已落库）再回写快照，
    并由调用方自己的实例锁串行化，失败重试即可收敛。
    """
    # 同 insert 降级：覆盖到的新凭据必须 revoked_at=0，否则重派后的令牌永不续期。
    _sets = ("repo_key=?, agent_type=?, user_id=?, token_sha256=?, expires_at=?, "
             "revoked_at=?")
    _set_params = [repo_key, agent_type, user_id, token_sha256, int(expires_at), 0]
    with _any_tx() as c:
        # 作废旧行必须同时打撤销标记：只缩短 expires_at 的话，10 分钟一轮的滑动续期
        # 会把旧的、已轮换掉的令牌重新推到 now+TTL（QA F1）。
        c.execute(
            "UPDATE session_api_tokens SET expires_at=?, revoked_at=? "
            "WHERE session_key=? AND CAST(expires_at AS INTEGER) > ?",
            (int(now), int(now), session_key, int(now)))
        try:
            c.execute(
                "INSERT INTO session_api_tokens "
                "(session_key, repo_key, agent_type, user_id, token_sha256, expires_at) "
                "VALUES (?,?,?,?,?,?)",
                (session_key, repo_key, agent_type, user_id, token_sha256, int(expires_at)))
        except Exception as exc:  # noqa: BLE001 —— 只处理唯一键冲突
            if not _is_unique_conflict(exc):
                raise
            c.execute(f"UPDATE session_api_tokens SET {_sets} WHERE session_key=?",
                      tuple(_set_params + [session_key]))



def api_token_insert(user_id, token_sha256: str, name: str, created_at: str,
                     valid_until: str | None = None) -> int:
    """插入用户级 API Key（只存 sha256）；NULL valid_until = 永久。"""
    with _any_cursor(write=True) as c:
        # MySQL 的 TEXT 不支持字面量 DEFAULT，scopes 必须显式写入（默认公开范围）。
        cur = c.execute(
            "INSERT INTO api_tokens (user_id, token_sha256, name, scopes, created_at, valid_until) "
            "VALUES (?,?,?,?,?,?)",
            (user_id, token_sha256, name, '["public"]', created_at, valid_until or None))
        return int(getattr(cur, "lastrowid", 0) or 0)


def api_token_by_sha(token_sha256: str) -> tuple | None:
    """按 sha256 取 (id, user_id, name, scopes, revoked, valid_until)。"""
    with _any_cursor() as c:
        c.execute("SELECT id, user_id, name, scopes, revoked, valid_until FROM api_tokens "
                  "WHERE token_sha256=?", (token_sha256,))
        return c.fetchone()


def api_token_touch(token_id, last_used_at: str) -> int:
    """更新最近使用时间（失败由调用方吞掉，不影响校验结果）。"""
    with _any_cursor(write=True) as c:
        cur = c.execute("UPDATE api_tokens SET last_used_at=? WHERE id=?",
                        (str(last_used_at), token_id))
        return int(getattr(cur, "rowcount", 0) or 0)


def api_token_revoke(token_id, user_id) -> int:
    """软吊销（revoked=1，保审计）；返回影响行数。"""
    with _any_cursor(write=True) as c:
        cur = c.execute("UPDATE api_tokens SET revoked=1 WHERE id=? AND user_id=?",
                        (token_id, user_id))
        return int(getattr(cur, "rowcount", 0) or 0)


def api_token_list(user_id) -> list[tuple]:
    """未吊销的 API Key 列表 (id, name, scopes, created_at, last_used_at, valid_until)，新的在前。"""
    with _any_cursor() as c:
        c.execute("SELECT id, name, scopes, created_at, last_used_at, valid_until FROM api_tokens "
                  "WHERE user_id=? AND revoked=0 ORDER BY id DESC", (user_id,))
        return [tuple(r) for r in (c.fetchall() or [])]


# ---------- 仓库改名迁移（mgmt 段：托管仓库主键重建 + 用户仓库 + 本域 repo_key 表） ----------

#: 以 repo_key 为索引的 mgmt 表（固定白名单，不接受调用方传表名）
REPO_KEY_TABLES = ("event_route_config", "agent_shared_knowledge",
                   "devops_pipeline_scene", "pipeline_instances",
                   # Issue #5472：未注册仓托管失败诊断随仓库级联清理，避免残留。
                   "grape_t_repo_host_failures")


def _mg_existing_tables(c) -> set:
    try:
        return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except Exception:
        try:
            return {list(r)[-1] for r in c.execute("SHOW TABLES")}
        except Exception:
            return set()


def _mg_has_repo_key(c, table: str) -> bool:
    try:
        return "repo_key" in [r[1] for r in c.execute(f"PRAGMA table_info({table})")]
    except Exception:
        return False


def _mg_unique_repo_key(c, table: str) -> bool:
    try:
        for ci in c.execute(f"PRAGMA table_info({table})"):
            if ci[5] == 1 and ci[1] == "repo_key":
                return True
        for idx in c.execute(f"PRAGMA index_list({table})"):
            if idx[2] == 1:
                cols = [x[2] for x in c.execute(f"PRAGMA index_info({idx[1]})")]
                if cols and cols[0] == "repo_key":
                    return True
    except Exception as exc:  # noqa: BLE001 - 探测失败按「无唯一约束」处理（两个分支都要能跑）
        log.debug(f"unique-repo-key probe skipped for {table}: {exc}")
    return False


def _mg_migrate_managed_repos(c, old: str, new: str, new_owner: str, new_repo: str) -> int:
    """managed_repos：repo_key 是主键 → DELETE 旧行 + INSERT 新行，保留全部托管字段。"""
    c.execute(
        "SELECT repo_owner, repo_name, full_name, webhook_id, dev_scene, host_status, "
        "bot_gitcode_token, gitcode_webhook_token, bot_username, github_webhook_token, "
        "bot_github_token, org_id, host_user_id, webhook_secret, created_at "
        "FROM managed_repos WHERE repo_key=?", (old,))
    row = c.fetchone()
    if not row:
        return 0
    (repo_owner, repo_name, full_name, webhook_id, dev_scene, host_status,
     bot_gc, wh_gc, bot_user, wh_gh, bot_gh, org_id, host_uid, wh_secret, created_at) = row
    new_full = f"{new_owner}/{new_repo}"
    c.execute("DELETE FROM managed_repos WHERE repo_key=?", (old,))
    try:
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, dev_scene, host_status, bot_gitcode_token, gitcode_webhook_token, "
            "bot_username, github_webhook_token, bot_github_token, org_id, host_user_id, "
            "webhook_secret, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (new, new_owner, new_repo, new_full, webhook_id, dev_scene or "", host_status or "",
             bot_gc or "", wh_gc or "", bot_user or "", wh_gh or "", bot_gh or "",
             org_id or "", host_uid or 0, wh_secret or "", created_at))
    except Exception:
        # 列不全时降级（兼容未迁移的库）
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, dev_scene, bot_gitcode_token, gitcode_webhook_token, bot_username, "
            "org_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (new, new_owner, new_repo, new_full, webhook_id, dev_scene or "",
             bot_gc or "", wh_gc or "", bot_user or "", org_id or ""))
    return 1


def _mg_migrate_user_repos(c, old: str, new: str, new_owner: str, new_repo: str) -> int:
    """user_repos：复合主键 (user_id, repo_key)，目标已存在时删旧留新。"""
    c.execute("SELECT user_id, owner, name, description, role, is_admin, is_join, "
              "created_at, synced_at FROM user_repos WHERE repo_key=?", (old,))
    rows = c.fetchall() or []
    if not rows:
        return 0
    cnt = 0
    for (uid, owner, name, desc, role, is_admin, is_join, created_at, synced_at) in rows:
        c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?", (uid, new))
        try:
            c.execute(
                "INSERT INTO user_repos (user_id, repo_key, owner, name, description, "
                "role, is_admin, is_join, created_at, synced_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (uid, new, new_owner, new_repo, desc or "", role or "",
                 is_admin or 0, is_join or 0, created_at or "", synced_at or ""))
        except Exception:
            c.execute(
                "INSERT INTO user_repos (user_id, repo_key, owner, name, role, is_admin) "
                "VALUES (?,?,?,?,?,?)",
                (uid, new, new_owner, new_repo, role or "", is_admin or 0))
        cnt += 1
    c.execute("DELETE FROM user_repos WHERE repo_key=?", (old,))
    return cnt


def migrate_repo_key_mgmt(repo_key: str, old_keys, new: str, new_owner: str,
                          new_repo: str) -> dict[str, int]:
    """同一事务内改写本域的仓库数据；返回 {表名: 改写行数}。"""
    keys = [str(k) for k in (old_keys or []) if k]
    out: dict[str, int] = {}
    with _any_tx() as c:
        existing = _mg_existing_tables(c)
        n = _mg_migrate_managed_repos(c, repo_key, new, new_owner, new_repo)
        if n:
            out["managed_repos"] = n
        n = _mg_migrate_user_repos(c, repo_key, new, new_owner, new_repo)
        if n:
            out["user_repos"] = n
        if keys:
            ph = ",".join(["?"] * len(keys))
            for tbl in REPO_KEY_TABLES:
                if tbl not in existing or not _mg_has_repo_key(c, tbl):
                    continue
                m = 0
                if _mg_unique_repo_key(c, tbl):
                    c.execute(f"SELECT repo_key FROM {tbl} WHERE repo_key IN ({ph})", keys)
                    for (rk,) in (c.fetchall() or []):
                        if c.execute(f"SELECT 1 FROM {tbl} WHERE repo_key=? LIMIT 1",
                                     (new,)).fetchone():
                            cur = c.execute(f"DELETE FROM {tbl} WHERE repo_key=?", (rk,))
                        else:
                            cur = c.execute(f"UPDATE {tbl} SET repo_key=? WHERE repo_key=?",
                                            (new, rk))
                        m += int(getattr(cur, "rowcount", 0) or 0)
                else:
                    cur = c.execute(f"UPDATE {tbl} SET repo_key=? WHERE repo_key IN ({ph})",
                                    [new] + keys)
                    m = int(getattr(cur, "rowcount", 0) or 0)
                if m:
                    out[tbl] = m
    return out


# ---------- 仓库级联清理（mgmt 段） ----------

def purge_repo_rows(keys, dry_run: bool = False) -> dict[str, int]:
    """删除/统计仓库在 mgmt 域的数据（知识库 + 引用 + 本域 repo_key 表）。"""
    _keys = [str(k) for k in (keys or []) if k]
    stats: dict[str, int] = {}
    if not _keys:
        return stats
    ph = ",".join(["?"] * len(_keys))
    with _any_tx() as c:
        existing = _mg_existing_tables(c)
        if dry_run:
            for tbl in REPO_KEY_TABLES:
                if tbl in existing:
                    c.execute(f"SELECT COUNT(*) FROM {tbl} WHERE repo_key IN ({ph})", _keys)
                    stats[tbl] = int((c.fetchone() or [0])[0] or 0)
            return stats

        # 1) 依赖子表：scene_knowledge_ref ← agent_shared_knowledge.id
        if "agent_shared_knowledge" in existing and "scene_knowledge_ref" in existing:
            c.execute(f"SELECT id FROM agent_shared_knowledge WHERE repo_key IN ({ph})", _keys)
            ids = [r[0] for r in (c.fetchall() or [])]
            if ids:
                _p = ",".join(["?"] * len(ids))
                cur = c.execute(f"DELETE FROM scene_knowledge_ref WHERE knowledge_id IN ({_p})", ids)
                stats["scene_knowledge_ref"] = int(getattr(cur, "rowcount", 0) or 0)
        # 2) 本域 repo_key 表直删
        for tbl in REPO_KEY_TABLES:
            if tbl not in existing:
                continue
            cur = c.execute(f"DELETE FROM {tbl} WHERE repo_key IN ({ph})", _keys)
            stats[tbl] = int(getattr(cur, "rowcount", 0) or 0)
    return stats


def _mgmt_purge_cred_types() -> tuple:
    """凭据清理口径的单一来源（域根常量，避免跨域依赖 repo_manager 私有符号）。"""
    from src.domains.mgmt import REPO_CRED_TYPES_ALL
    return tuple(REPO_CRED_TYPES_ALL)


def purge_repo_credentials(keys, dry_run: bool = False) -> dict[str, int]:
    """删除/统计仓库级凭据行（Issue #5472：解除托管必须清 bot/webhook/workflows_write）。

    表归 insight 域，删除走该域 public 原语；本函数只是 mgmt/kernel 级联清理
    的统一调用口，避免 kernel 直连 insight（架构 R1）。``dry_run`` 只统计非空行，
    **不解密令牌**（避免只读审计触发解密）；返回统计 dict。
    """
    _keys = [str(k) for k in (keys or []) if k]
    if not _keys:
        return {}
    try:
        from src.domains.insight import public as _insight_public
    except Exception as e:
        log.warning(f"purge_repo_credentials: insight public unavailable: {e}")
        return {}
    # 与 invalidate_repo_bot_credentials 共用同一凭据口径/删除实现，避免双份逻辑。
    _cred_types = _mgmt_purge_cred_types()
    if not _cred_types:
        return {}
    count = 0
    for rk in _keys:
        if dry_run:
            for cred_type in _cred_types:
                try:
                    if _insight_public.repo_credential_value(rk, cred_type):
                        count += 1
                except Exception as e:
                    log.warning(f"purge_repo_credentials: {cred_type} failed repo={rk}: {e}")
            continue
        # 仅非 dry-run 且确要撤销时才解密明文令牌；dry-run 只做存在性统计。
        _bot_token = ""
        try:
            _bot_token = repo_credential_value(rk, "bot") or ""
        except Exception:
            _bot_token = ""
        try:
            from src.domains.mgmt.user.repo_manager import (
                purge_repo_credential_types as _purge_cred_types,
            )
            _res = _purge_cred_types(rk, _cred_types, token=_bot_token)
            count += sum(int(v or 0) for v in (_res.get("deleted") or {}).values())
        except Exception as e:
            log.warning(f"purge_repo_credentials: purge failed repo={rk}: {e}")
    return {"grape_t_repo_credentials": count} if (count or not dry_run) else {}


# ---------- 渠道租约续用（bot_lease 的 acquire/续期/批量视角；表归 mgmt） ----------

def lease_acquire_row(lease_key: str, channel_type: str, installation_id: str, token: str,
                     owner: str, expires_at: str, now: str) -> bool:
    """惰性建行 + CAS 抢占（两句同一事务）。

    与 `acquire_channel_lease` 的差别：这里先 `INSERT OR IGNORE` 铺行、再 UPDATE 抢占，
    抢占条件只认「token 为空 / 到期为空 / 已过期」（不含同 token 重入）。
    时钟口径：now/expires_at 都由调用方按 Python UTC 生成，不用数据库时间函数。
    """
    with _any_tx() as c:
        c.execute(
            "INSERT OR IGNORE INTO grape_t_channel_lease "
            "(lease_key, channel_type, installation_id, updated_at) VALUES (?,?,?,?)",
            (lease_key, channel_type, installation_id, now))
        cur = c.execute(
            "UPDATE grape_t_channel_lease "
            "SET lease_token = ?, lease_expires_at = ?, lease_owner = ?, "
            "    lease_acquired_at = ?, updated_at = ? "
            "WHERE lease_key = ? "
            "  AND (lease_token IS NULL OR lease_expires_at IS NULL OR lease_expires_at < ?)",
            (token, expires_at, owner, now, now, lease_key, now))
        return int(getattr(cur, "rowcount", 0) or 0) > 0


def lease_renew_expiry(lease_key: str, token: str, expires_at: str, now: str) -> int:
    """续期（只改到期时间，不动 token/owner）；返回影响行数。"""
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE grape_t_channel_lease SET lease_expires_at = ?, updated_at = ? "
            "WHERE lease_key = ? AND lease_token = ?",
            (expires_at, now, lease_key, token))
        return int(getattr(cur, "rowcount", 0) or 0)


def lease_renew_all_by_owner(owner: str, expires_at: str, now: str) -> int:
    """某个 owner 持有的全部租约统一续期；返回影响行数。"""
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE grape_t_channel_lease SET lease_expires_at = ?, updated_at = ? "
            "WHERE lease_owner = ? AND lease_token IS NOT NULL", (expires_at, now, owner))
        return int(getattr(cur, "rowcount", 0) or 0)


def lease_tokens_by_keys(keys) -> dict:
    """批量取 {lease_key: lease_token}（对账用）。"""
    _keys = [str(k) for k in (keys or []) if k]
    if not _keys:
        return {}
    ph = ",".join(["?"] * len(_keys))
    with _any_cursor() as c:
        c.execute(f"SELECT lease_key, lease_token FROM grape_t_channel_lease "
                  f"WHERE lease_key IN ({ph})", _keys)
        return {r[0]: r[1] for r in (c.fetchall() or [])}


def lease_keys_valid(now: str) -> set:
    """当前仍有效的租约键集合（token 非空且未过期）。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT lease_key FROM grape_t_channel_lease "
            "WHERE lease_token IS NOT NULL AND lease_expires_at IS NOT NULL "
            "  AND lease_expires_at >= ?", (now,))
        return {r[0] for r in (c.fetchall() or [])}


def lease_owner_info(lease_key: str) -> tuple | None:
    """租约当前 (owner, token, expires_at)。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT COALESCE(lease_owner,''), COALESCE(lease_token,''), lease_expires_at "
            "FROM grape_t_channel_lease WHERE lease_key=?", (lease_key,))
        return c.fetchone()


def lease_owner_by_key(lease_key: str, cursor: Any = None) -> str:
    """按 lease_key 取 owner（任意拓扑；空串 = 无行 / owner 为 NULL）。

    只暴露 owner 一列（token 是凭据，消费侧无需要）：原调用方（runtime/im/outbox 的
    `lease_owner_of`）就是这样读的 —— 列序 `COALESCE(lease_owner,'')` 单列逐字照抄。
    `cursor` 非空且单库/测试拓扑 → 复用调用方游标（调用方的库就是本库，不必再开连接，
    也不嵌套 db_lock）；自有 DSN → 忽略它，走 mgmt 连接（那正是原来 1146 的来源）。
    """
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("lease_owner_by_key"), (str(lease_key or ""),))
        row = c.fetchone()
    return str(row[0]) if row and row[0] else ""


def lease_owned_installations_by_owner(owner: str, cursor: Any = None) -> list[tuple]:
    """某 owner 持有的 (installation_id, channel_type)（最多 200 行，最近更新优先）。

    谓词 `lease_owner=? AND installation_id<>''`、`ORDER BY updated_at DESC`、字面
    `LIMIT 200` 全部逐字照抄原语句；`cursor` 语义同 `lease_owner_by_key`。
    """
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("lease_owned_installations_by_owner"), (str(owner or ""),))
        return [tuple(r) for r in (c.fetchall() or [])]


_LEASE_EXPIRY_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f")


def _lease_expiry_alive(expires_at: Any, now: Any = None) -> bool:
    """租约是否仍在有效期内（空值/脏值一律按「已失效」）。

    到期列是文本，写侧有两条口径、都是 UTC：
      - 主续约路径 `bot_lease._future` → `"YYYY-MM-DD HH:MM:SS"`；
      - `acquire_channel_lease`（lib 抢租约）→ `datetime.isoformat()`，
        形如 `"YYYY-MM-DDTHH:MM:SS+00:00"`。
    逐字比大小会把 ISO 行判成「永远未过期」——同一 UTC 日第 11 个字符
    `T`(84) > 空格(32)。两种口径的判定只在这一点收口，调用方（两条 IM 路由）
    不再各写一份比较。
    """
    raw = str(expires_at or "").strip()
    if not raw:
        return False
    dt = None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        for fmt in _LEASE_EXPIRY_FORMATS:
            try:
                dt = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return False
    if dt.tzinfo is None:          # 两种写法都是 UTC 口径，补上时区再比
        dt = dt.replace(tzinfo=timezone.utc)
    ref = now if now is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return dt > ref


def live_channel_lease_owners(cursor: Any = None) -> dict:
    """全集群「谁正在维护哪条渠道」的快照（installation_id → lease_owner）。

    用途：IM 渠道页的「已连接」口径。四台主控按租约分片各连一部分，
    单台进程的 supervisor 只知道自己那几条，直接拿它当 connected 会让
    其余三台连着的渠道显示成「已配置 · 未连接」。租约表是跨进程唯一真源：
    **owner 非空且未过期**才计入（到期判定走 `_lease_expiry_alive`，
    同时吃空格与 ISO 两种写入口径）。
    `cursor` 语义同 `lease_owner_by_key`；SQL 登记在 `_ANY_QUERIES`（跨域读白名单口径），
    走 `_any_sql` 以便两种方言都能翻译。
    """
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("live_channel_lease_owners"))
        rows = c.fetchall() or []
    now = datetime.now(timezone.utc)
    out: dict[str, str] = {}
    for row in rows:
        lease_key, inst_id, owner, expires = (str(row[0] or ""), str(row[1] or ""),
                                              str(row[2] or ""), str(row[3] or ""))
        # installation_id 列可能为空（另一条写入口只落 lease_key），回落到 key 的右半段
        rid = inst_id or (lease_key.split(":", 1)[1] if ":" in lease_key else "")
        if not rid or not owner or not _lease_expiry_alive(expires, now):
            continue
        out[rid] = owner
    return out


def installation_status(installation_id: str):
    """渠道安装状态（无行返回 None）。"""
    with _any_cursor() as c:
        c.execute("SELECT status FROM grape_t_channel_installation WHERE id=?", (installation_id,))
        row = c.fetchone()
    return row[0] if row else None


def installation_active_rows(cursor: str = "", limit: int = 500) -> list[tuple]:
    """active 安装分页（id, channel_type），按 id 游标推进。"""
    with _any_cursor() as c:
        c.execute("SELECT id, channel_type FROM grape_t_channel_installation "
                  "WHERE status='active' AND id > ? ORDER BY id LIMIT ?", (cursor, int(limit)))
        return [tuple(r) for r in (c.fetchall() or [])]


# ---------- 告警收件人（repo 成员 / 映射全量；表归 mgmt） ----------

def repo_member_user_ids(repo_keys) -> list[int]:
    """仓库成员 user_id 并集（去重）；repo_keys 为空返回空列表。"""
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(f"SELECT DISTINCT user_id FROM user_repos WHERE repo_key IN ({ph})", keys)
        return [int(r[0]) for r in (c.fetchall() or []) if r and r[0]]


def mapped_feishu_user_ids() -> list[int]:
    """绑定了飞书 open_id 的账号 id 全量（收件人兜底）。"""
    with _any_cursor() as c:
        c.execute("SELECT DISTINCT user_id FROM unified_user_mapping"
                  " WHERE feishu_open_id!='' AND user_id IS NOT NULL "
                  "AND user_id NOT IN ('', '0')")
        return [int(r[0]) for r in (c.fetchall() or []) if r and r[0]]


# ---------- 渠道入站去重 / 会话绑定（engine_wiring 的 IM 侧；表归 mgmt） ----------
#
# 与 W2 那批 `db_registry.cursor("mgmt") + %s/NOW()` 原语的区别：这批走 `_any_cursor/_any_tx`，
# 单库/测试拓扑回落进程主库、三库拓扑走 mgmt 自有 DSN，方言一律可移植（`?` + 调用方传时间）。

def inbound_dedup_seen(installation_id: str, message_id: str) -> bool:
    """该入站消息是否已处理过（占位行存在即视为已处理）。"""
    with _any_cursor() as c:
        c.execute("SELECT 1 FROM grape_t_channel_inbound_dedup "
                  "WHERE installation_id=? AND message_id=?", (installation_id, message_id))
        return c.fetchone() is not None


def inbound_dedup_claim(installation_id: str, message_id: str, token: str,
                        now: str = "") -> bool:
    """抢占去重位（首占返回 True）；依赖 (installation_id, message_id) 唯一键幂等。"""
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO grape_t_channel_inbound_dedup "
            "(installation_id, message_id, state, claim_token) VALUES (?,?, 'claimed', ?)",
            (installation_id, message_id, token))
        return int(getattr(cur, "rowcount", 0) or 0) > 0


def inbound_dedup_set_state(installation_id: str, message_id: str, state: str, now: str = "") -> bool:
    """把去重位状态推进（claimed → marked 等）；返回是否命中行。"""
    with _any_cursor(write=True) as c:
        cur = c.execute("UPDATE grape_t_channel_inbound_dedup SET state=? "
                        "WHERE installation_id=? AND message_id=?",
                        (state, installation_id, message_id))
        return int(getattr(cur, "rowcount", 0) or 0) > 0


def inbound_dedup_release(installation_id: str, message_id: str) -> None:
    """放弃去重位（处理失败允许重投）。"""
    with _any_cursor(write=True) as c:
        c.execute("DELETE FROM grape_t_channel_inbound_dedup "
                  "WHERE installation_id=? AND message_id=?", (installation_id, message_id))


def inbound_dedup_load(installation_id: str, limit: int = 2000) -> list[tuple]:
    """冷启动装载该 installation 已落库的去重位（message_id, state, claim_token）。

    按 created_at 从新到旧返回；调用方反转后得到旧→新顺序，供有界内存集淘汰最旧。
    """
    with _any_cursor() as c:
        c.execute(
            "SELECT message_id, state, claim_token FROM grape_t_channel_inbound_dedup "
            "WHERE installation_id=? ORDER BY created_at DESC, message_id DESC LIMIT ?",
            (installation_id, int(limit)))
        return [tuple(r) for r in (c.fetchall() or [])]


def inbound_dedup_apply_batch(ops: list[tuple]) -> int:
    """批量落库去重位变更，单事务提交。

    ops 每项为 (installation_id, message_id, state, claim_token)；
    state='deleted' 删除该位，'marked' 仅更新已有 claim（已删除的行不得复活），
    'claimed' 幂等插入。
    """
    if not ops:
        return 0
    applied = 0
    with _any_tx() as c:
        for installation_id, message_id, state, token in ops:
            if state == "deleted":
                c.execute(
                    "DELETE FROM grape_t_channel_inbound_dedup "
                    "WHERE installation_id=? AND message_id=?",
                    (installation_id, message_id))
            elif state == "marked":
                c.execute(
                    "UPDATE grape_t_channel_inbound_dedup SET state='marked', claim_token='' "
                    "WHERE installation_id=? AND message_id=?",
                    (installation_id, message_id))
            else:
                c.execute(
                    "INSERT OR IGNORE INTO grape_t_channel_inbound_dedup "
                    "(installation_id, message_id, state, claim_token) "
                    "VALUES (?,?,?,?)",
                    (installation_id, message_id, state or "claimed", token or ""))
            applied += 1
    return applied


def inbound_message_save_and_mark(installation_id: str, message_id: str, chat_id: str,
                                  sender_id: str, text: str) -> None:
    """落库入站消息 + 去重位推进到 marked（同一事务：崩溃重投不丢不重）。"""
    with _any_tx() as c:
        c.execute(
            "INSERT OR IGNORE INTO grape_t_channel_inbound_message "
            "(installation_id, message_id, chat_id, sender_id, text) VALUES (?,?,?,?,?)",
            (installation_id, message_id, chat_id, sender_id, (text or "")[:8000]))
        # 仅推进已存在的 claim 行：不存在说明已被跨进程 release 删除，不得复活。
        c.execute("UPDATE grape_t_channel_inbound_dedup SET state='marked' "
                  "WHERE installation_id=? AND message_id=?", (installation_id, message_id))


def chat_binding_get(installation_id: str, channel_chat_id: str) -> tuple | None:
    """取会话绑定 8 列（installation_id, channel_chat_id, chat_type, scope, repo_key,
    agent_type, runtime_session_id, config）。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT installation_id, channel_chat_id, chat_type, scope, repo_key, "
            "agent_type, runtime_session_id, config "
            "FROM grape_t_channel_chat_session_binding "
            "WHERE installation_id=? AND channel_chat_id=?", (installation_id, channel_chat_id))
        return c.fetchone()


def chat_binding_upsert(installation_id: str, channel_chat_id: str, binding_id: str,
                        channel_type: str, chat_type: str, scope: str, repo_key: str,
                        agent_type: str, runtime_session_id: str, config_json: str,
                        now: str) -> str:
    """绑定 upsert（按 installation+chat 定位，主键 id 由调用方给）；返回生效的 id。"""
    with _any_tx() as c:
        c.execute("SELECT id FROM grape_t_channel_chat_session_binding "
                  "WHERE installation_id=? AND channel_chat_id=?",
                  (installation_id, channel_chat_id))
        row = c.fetchone()
        row_id = (row[0] if row else binding_id)
        cur = c.execute(
            "UPDATE grape_t_channel_chat_session_binding SET channel_type=?, chat_type=?, "
            "scope=?, repo_key=?, agent_type=?, runtime_session_id=?, config=?, "
            "last_active_at=?, updated_at=? WHERE id=?",
            (channel_type, chat_type, scope, repo_key, agent_type, runtime_session_id,
             config_json, now, now, row_id))
        if int(getattr(cur, "rowcount", 0) or 0) <= 0:
            c.execute(
                "INSERT INTO grape_t_channel_chat_session_binding "
                "(id, installation_id, channel_type, channel_chat_id, chat_type, scope, "
                "repo_key, agent_type, runtime_session_id, config, last_active_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (row_id, installation_id, channel_type, channel_chat_id, chat_type, scope,
                 repo_key, agent_type, runtime_session_id, config_json, now))
        return row_id


def sender_identity_user(installation_id: str, platform_user_id: str) -> str:
    """发送者身份映射查 grape 用户 id（无映射返回空串）。"""
    with _any_cursor() as c:
        c.execute("SELECT user_id FROM grape_t_channel_sender_identity "
                  "WHERE installation_id=? AND platform_user_id=?",
                  (installation_id, platform_user_id))
        row = c.fetchone()
    return str(row[0]) if row and row[0] else ""


def sender_identity_bind(installation_id: str, platform_user_id: str,
                         stable_id: str, user_id: str) -> None:
    """身份绑定 upsert（(installation_id, platform_user_id) 唯一）；两段式避开 ON CONFLICT。"""
    with _any_tx() as c:
        cur = c.execute("UPDATE grape_t_channel_sender_identity SET user_id=?, "
                        "platform_stable_user_id=? WHERE installation_id=? AND platform_user_id=?",
                        (user_id, stable_id or "", installation_id, platform_user_id))
        if int(getattr(cur, "rowcount", 0) or 0) <= 0:
            c.execute("INSERT OR IGNORE INTO grape_t_channel_sender_identity "
                      "(installation_id, platform_user_id, platform_stable_user_id, user_id) "
                      "VALUES (?,?,?,?)",
                      (installation_id, platform_user_id, stable_id or "", user_id))


def mapped_user_by_channel(open_id: str, channel_type: str = "") -> str:
    """按渠道外部 id 取 grape 用户 id（列名白名单：钉钉 dingtalk_user_id，其余 feishu_open_id）。"""
    if not open_id:
        return ""
    col = "dingtalk_user_id" if (channel_type or "") == "dingtalk" else "feishu_open_id"
    with _any_cursor() as c:
        c.execute(f"SELECT user_id FROM unified_user_mapping WHERE {col}=? LIMIT 1", (open_id,))
        row = c.fetchone()
    return str(row[0]) if row and row[0] else ""


def installation_active_configs_any() -> list[tuple]:
    """活跃安装的 (id, config)，按拓扑自适应连接（替代需要外部 conn 的旧签名）。"""
    with _any_cursor() as c:
        c.execute("SELECT id, config FROM grape_t_channel_installation WHERE status='active'")
        return [tuple(r) for r in (c.fetchall() or [])]


def installation_set_config_any(cfg_json: str, row_id) -> int:
    """就地写回某安装行的 config；返回影响行数。"""
    with _any_cursor(write=True) as c:
        cur = c.execute("UPDATE grape_t_channel_installation SET config=? WHERE id=?",
                        (cfg_json, row_id))
        return int(getattr(cur, "rowcount", 0) or 0)


def installation_active_installs_any() -> list[tuple]:
    """活跃安装六列 (id, scope, owner_user_id, repo_key, config, status)。"""
    with _any_cursor() as c:
        c.execute("SELECT id, scope, owner_user_id, repo_key, config, status "
                  "FROM grape_t_channel_installation WHERE status='active'")
        return [tuple(r) for r in (c.fetchall() or [])]


def installation_provider_rows_any(conn: Any = None) -> list[tuple]:
    """活跃安装八列 (id, channel_type, scope, owner_user_id, repo_key, config,
    config_fingerprint, status)——Supervisor 的 installation_provider 枚举来源。

    原实现在 runtime 进程里用 `engine_wiring._connect(db_path)`（钉住 runtime 库的 IM
    句柄）直发 SQL：三库拓扑下该库没有本表（视图 0）→ 1146，被 supervisor 的
    `except → log.warning → 下一轮继续` 吞成「一个安装都扫不到」——引擎整体不接管任何
    渠道，日志只留一行 scan round failed，线索指向 DB 抖动而不是「库不对」。

    拓扑取舍（两条拓扑各用各的连接，SQL 只在本域留这一份）：
      - 单库 / 测试：**复用调用方 conn**（sqlite 线程亲和：conn 与其游标都在同一个 worker
        线程内创建/使用；关闭仍归调用方）。`conn=None` → 进程主库 + db_lock。
      - 自有 DSN：**忽略**调用方 conn —— 那是 runtime 库句柄，读不到本域表；改用本域连接。

    `status='active'` 过滤与「不排序」都是原口径：枚举顺序由调用方的哈希环归属决定，
    这里加 ORDER BY 会改变首轮接管顺序，属行为变更而非归位。
    """
    caller_cursor = None
    if conn is not None and not db_registry.uses_own_dsn("mgmt"):
        caller_cursor = conn.cursor()
    with _owner_cursor(caller_cursor) as c:
        c.execute(_any_sql("installation_provider_active_rows"))
        return [tuple(r) for r in (c.fetchall() or [])]


def installation_status_counts_any() -> list[tuple]:
    """按状态分组的安装数 (status, count)（/api/im/status 汇总用）。"""
    return [tuple(r) for r in read_all_any("installation_status_counts")]


def installation_list_any() -> list[tuple]:
    """全部安装八列 (id, channel_type, scope, owner_user_id, repo_key, config, status,
    updated_at)，updated_at 倒序；可见性过滤与 secret 掩码留在调用方。"""
    return [tuple(r) for r in read_all_any("installation_list_all")]


def installation_owner_by_id_any(row_id) -> tuple | None:
    """按 id 取 (scope, owner_user_id, repo_key)（启停前的权限判定）；不存在返回 None。"""
    return read_one_any("installation_owner_by_id", (row_id,))


def installation_detail_by_id_any(row_id) -> tuple | None:
    """按 id 取 (channel_type, scope, owner_user_id, repo_key, config)。"""
    return read_one_any("installation_detail_by_id", (row_id,))


def installation_set_status_any(status: str, row_id) -> int:
    """引擎侧启停：只改 status 与 updated_at（不动 legacy 表），返回影响行数。"""
    return exec_any("installation_update_status", (status, row_id))


def installation_set_config_and_fingerprint_any(cfg_json: str, fingerprint: str, row_id) -> int:
    """渠道 config 与指纹同一语句落库（配置变了指纹必须跟着变），返回影响行数。"""
    return exec_any("installation_update_config_fp", (cfg_json, fingerprint, row_id))


def installation_active_configs_by_type_any(channel_type: str) -> list[tuple]:
    """某渠道类型下全部活跃安装的 (config,)（「是否还有别的安装启用着」判定）。"""
    return [tuple(r) for r in read_all_any("installation_active_configs_by_type",
                                           (channel_type,))]


def installation_repo_app_ids_any(repo_key: str) -> set[str]:
    """某仓库的仓库轨安装（scope='repo'、active）所用 legacy_app_id 集合。

    对应原 `vod_handler_async._repo_app_ids`：A2 收尾后 `devops_agent_session.im_app_id`
    已 DROP，「这个 bot 是不是该仓库的 VOD」只能由本表回答。空值/空串 install 行被
    `COALESCE(...)<>''` 过滤（与原语句一致），结果按原实现转成 str 并去重；无行 → 空集合。
    """
    return {str(r[0]) for r in read_all_any("installation_repo_app_ids", (repo_key,)) if r[0]}


def installation_repo_keys_by_app_any(app_id: str) -> list[str]:
    """某 bot（legacy_app_id）名下已配置 VOD 的仓库轨 repo_key 列表（去重，无序）。

    对应原 `vod_handler_async._list_vod_repos` 的查询部分：只认 scope='repo'、active、
    且 repo_key 非空；**不加 ORDER BY**——原语句是 `SELECT DISTINCT` 无序，调用方按
    到达顺序分页，本轮不擅自固化顺序。返回原值（不做 str 归一），空值已由 SQL 过滤。
    """
    return [r[0] for r in read_all_any("installation_repo_keys_by_app", (app_id,)) if r[0]]


def installation_user_active_rows_any(owner_user_id: Any, cursor: Any = None) -> list[tuple]:
    """某用户名下 active 安装的三列 (id, channel_type, config)，updated_at 倒序。

    对应原 `notify.active_targets` 的查询：只认 scope='user' 且 status='active'（revoked /
    disabled 都不参与扇出——这是通知口径，不是回显口径，别与
    `installation_user_channel_rows_any` 混用）。**不做去重**：同渠道多条并存时原实现
    按首见保留（`seen` 集合在调用方），这里原样给出全部行。

    `cursor` 语义同 `account_id_by_username_ci_any`：单库 / 测试拓扑复用调用方游标
    （调用方的库就是本域库），自有 DSN 拓扑忽略它、走 mgmt 连接。调用方（im/notify）
    的连接是**调用期**按 `DEVOPS_DB_PATH` 现取的，而 `*_any` 回落的是 import 期绑定的
    进程主库 —— 不带游标，测试里那种「每用例换库」的 fixture 会读到另一个库。
    """
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("installation_user_active_rows"), (str(owner_user_id),))
        return [tuple(r) for r in (c.fetchall() or [])]


def installation_id_by_user_app_any(app_id: str, owner_user_id: str) -> str:
    """按 (app, owner) 取 active user 轨安装 id（扫码换机器人后定位新行）；无行返回空串。"""
    if not app_id or not owner_user_id:
        return ""
    row = read_one_any("installation_user_id_by_app", (str(app_id), str(owner_user_id)))
    return str(row[0]) if row and row[0] else ""


def sender_identities_by_installation(installation_id: str) -> list[tuple]:
    """某安装下的身份绑定行 (platform_user_id, platform_stable_user_id, user_id)。"""
    if not installation_id:
        return []
    return [tuple(r) for r in read_all_any("installation_sender_identities",
                                           (str(installation_id),))]


def installation_p2p_chat_ids_any(installation_id: Any, cursor: Any = None) -> list[tuple]:
    """该安装下的 p2p 会话 id 单列 `(channel_chat_id,)`，updated_at 倒序。

    对应原 `notify.p2p_chat_id` 的查询：chat_type='p2p' 且 channel_chat_id 非空；
    **不加 LIMIT**（原语句没有），「优先非话题会话（不含 '#'）」的挑选规则留在调用方
    —— 那是渠道方言（Slack `Dxxx#ts`）的业务口径，不属于本域。`cursor` 语义同上。
    """
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("chat_binding_p2p_channels"), (str(installation_id),))
        return [tuple(r) for r in (c.fetchall() or [])]


def outbound_card_put_any(out_track_id: str, installation_id: str = "",
                          channel_type: str = "dingtalk", channel_chat_id: str = "",
                          chat_type: str = "p2p", sender_staff_id: str = "",
                          card_template_id: str = "",
                          cursor: Any = None) -> int:
    """互动卡片台账整行登记（主键 out_track_id），返回影响行数。

    对应原 `im/engine/outbound_cards._save_sync` 的 `INSERT OR REPLACE`：**整行替换**，
    不是 outbox 那条「只更新状态」的部分 upsert（两者列集与语义都不同，别互相复用）。
    默认值（`channel_type='dingtalk'` / `chat_type='p2p'`）与原语句逐字一致：
    原实现把 `entry.get(...) or "<默认>"` 算好后当参数传，这里由调用点保持同一口径，
    函数只做参数转发、不替调用方填默认值——传入什么就写什么。

    `cursor` 语义见 `_owner_write_cursor`：单库/测试拓扑复用调用方游标（提交由调用方
    负责，调用点保留原 `conn.commit()`）；自有 DSN 拓扑忽略它、走 mgmt 连接（autocommit）。
    """
    with _owner_write_cursor(cursor) as c:
        cur = c.execute(_any_sql("outbound_card_put"),
                        (out_track_id, installation_id, channel_type, channel_chat_id,
                         chat_type, sender_staff_id, card_template_id))
        return int(getattr(cur, "rowcount", 0) or 0)


def outbound_card_chat_row_any(out_track_id: str, cursor: Any = None) -> Any | None:
    """按 outTrackId 取卡片台账的 5 列会话信息，无行返回 None。

    对应原 `im/engine/outbound_cards._load_sync` 的查询：列序
    `(channel_chat_id, chat_type, sender_staff_id, installation_id, card_template_id)`
    逐字照抄；**返回整行**（不是拆成 dict）——「行在但某列为 NULL」与「无行」在原实现里
    是两个分支（前者用 `or` 兜默认值、后者返回 None），返回标量会合并它们。
    `cursor` 语义同 `installation_p2p_chat_ids_any`。
    """
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("outbound_card_chat_row"), (out_track_id,))
        return c.fetchone()


# ---------- GSB 服务注册表（kernel/gsb/registry.py 的 SQL 全部收在此处） ----------
#
# 归位理由：gsb_service_registry 是唯一一张「所有域进程都写」的基础设施表，归属 mgmt
# （configs/table_ownership.json）。原实现在 kernel 里用进程主库直连——单库拓扑没问
# 题，三库拓扑下每个域把注册写进自己那个库：注册不报错，但跨域互相发现不到（静默失效，
# 不是能看到 1146 的那种故障）。SQL 收到本域后，任一域进程的注册/心跳/发现都落同一张
# mgmt 表；单库 / 测试拓扑由任意拓扑原语回落进程主库，行为与改前逐字一致。
# 方言：`?` 占位符 + INSERT OR REPLACE（mysql_compat 翻译成 REPLACE INTO）。


def gsb_registry_ddl() -> str:
    """注册表建表语句（DDL 走函数返回：调用方不得 import 常量属性）。"""
    return (
        "CREATE TABLE IF NOT EXISTS gsb_service_registry (\n"
        "    service_name   TEXT PRIMARY KEY,\n"
        "    base_url       TEXT NOT NULL,\n"
        "    health_url     TEXT,\n"
        "    version        TEXT DEFAULT '1',\n"
        "    status         TEXT DEFAULT 'online',\n"
        "    last_heartbeat REAL DEFAULT 0,\n"
        "    metadata       TEXT DEFAULT '{}'\n"
        ")"
    )


def ensure_gsb_registry_schema() -> None:
    """幂等建表 + 旧库补 version 列。

    ``CREATE TABLE IF NOT EXISTS`` 不会给已存在的表加列，而注册语句显式写 version：
    旧库上注册会被异常吞成无限重试，所以补一次 best-effort 的 ADD COLUMN。列已存在时
    忽略报错（SQLite / MySQL 文案不同），只落 debug 日志。
    """
    with _any_cursor(write=True) as c:
        c.execute(gsb_registry_ddl())
        try:
            c.execute("ALTER TABLE gsb_service_registry "
                      "ADD COLUMN version TEXT DEFAULT '1'")
        except Exception as exc:  # noqa: BLE001 - 列已存在（两种后端报错文案不同）
            log.debug(f"gsb registry version column already present: {exc}")


def _any_dict_rows(name: str, params: tuple = ()) -> list[dict[str, Any]]:
    """按具名查询读多行并转 dict。

    列名取自游标 description（SQLite 行工厂 / MySQL DictCursor 均可），与 kernel 原
    `_rows_to_dicts` 同口径；空结果返回空列表（不返回 None，调用方无需判空）。
    """
    with _any_cursor() as c:
        c.execute(_any_sql(name), params)
        rows = list(c.fetchall() or [])
        cols = [d[0] for d in c.description] if c.description else []
    if not rows:
        return []
    if hasattr(rows[0], "keys"):
        return [dict(r) for r in rows]
    return [dict(zip(cols, r)) for r in rows]


def gsb_register(name: str, base_url: str, health_url: Any, version: str,
                 last_heartbeat: float, metadata_json: str) -> int:
    """注册/覆盖一条服务实例行（主键 service_name 覆盖，语义同 INSERT OR REPLACE）。

    status 固定写回 'online'：与原语句一致，重新注册即视为上线。
    """
    return exec_any("gsb_service_upsert",
                    (name, base_url, health_url, version, last_heartbeat, metadata_json))


def gsb_heartbeat(name: str, last_heartbeat: float) -> int:
    """刷新某服务的心跳时间并置 online，返回影响行数（0=该行已被删）。"""
    return exec_any("gsb_service_heartbeat", (last_heartbeat, name))


def gsb_discover_row(name: str) -> dict[str, Any]:
    """按服务名取 online 行（全列）；无行返回 {}（心跳超时判定留在调用方 GSB 语义里）。"""
    rows = _any_dict_rows("gsb_service_online_row", (name,))
    return rows[0] if rows else {}


def gsb_online_services(cutoff: float) -> list[dict[str, Any]]:
    """心跳晚于 cutoff 的全部 online 行，按服务名排序。"""
    return _any_dict_rows("gsb_services_online", (cutoff,))


def gsb_instances(service: str, cutoff: float, include_offline: bool = False) -> list[dict[str, Any]]:
    """某基础服务的全部实例行（裸键 ``service`` 与 ``service@ns`` 两类）。

    通配符值 ``service@%`` 在本域拼（是参数值，不是表名/列名，调用方不得传 SQL 片段）；
    不取名 ``include_offline`` 时只保留 online 且心跳晚于 cutoff 的行。
    """
    pattern = f"{service}@%"
    if include_offline:
        return _any_dict_rows("gsb_instances", (service, pattern))
    return _any_dict_rows("gsb_instances_online", (service, pattern, cutoff))


def gsb_all_services(include_offline: bool = True) -> list[dict[str, Any]]:
    """注册表全部行（运维视角）；include_offline=False 只看 status='online'。"""
    name = "gsb_services_all" if include_offline else "gsb_services_online_only"
    return _any_dict_rows(name)


def gsb_mark_offline(name: str) -> int:
    """注销：把该服务行标 offline（保留行与 base_url/metadata 便于排查）。"""
    return exec_any("gsb_service_mark_offline", (name,))


def gsb_purge_stale(cutoff: float) -> int:
    """把心跳早于 cutoff 的 online 行标 offline，返回受影响行数。"""
    return exec_any("gsb_service_purge_stale", (cutoff,))


# ---------- 反馈状态联动（api/feedback_status.py；任意拓扑） ----------
# user_feedback 归本域。原实现从 api 进程主库直发四条 SQL（两条读、两条写），
# 三库拆分后 api 进程库没有该表（视图 0）→ 两处顶层 except 把 1146 吞成
# 「0 条更新」：反馈状态联动（#673）在独立部署下永久无效且日志看不出。
# 这里只交出数据与回写动作，状态推导/只升不降/游标轮转仍留在调用方（那是业务口径）。


def feedback_external_sync_page(after_id: Any, limit: int) -> list[tuple]:
    """外部 Issue 联动的待同步行
    [(id, status, repo_key, issue_number, issue_url, handler_name)]。

    列序与原查询逐字一致（调用方按下标解包）。只取 source='user'、已转换
    （issue_url 非空）、无内部 issue 映射（issue_id 为 NULL 或 0）、未软删、
    且状态不为 closed 的行；按 id 升序键集分页（游标语义在调用方）。
    """
    if limit is None or int(limit) <= 0:
        return []
    return [tuple(r) for r in read_all_any(
        "feedback_external_sync_rows", (after_id, int(limit)))]


def feedback_mark_status_if_live(fid: Any, status: str) -> int:
    """回写单行状态（`is_deleted=0` 守卫，与原外部联动 UPDATE 逐字一致）。

    原实现对每行独立提交，这里保持自提交（exec_any），不并入批量事务。
    """
    return exec_any("feedback_external_mark_status", (status, fid))


def feedback_internal_sync_page(after_id: Any, limit: int) -> list[tuple]:
    """内部映射联动的待评估行 [(id, status, issue_id, handler_name)]，按 id 升序键集分页。

    列序与原 JOIN 语句的左表列逐字一致；右表（issue，runtime 域）由调用方取回后
    在 Python 侧做内连接。谓词照抄：issue_url 非空、issue_id 非 NULL、未软删。
    """
    if limit is None or int(limit) <= 0:
        return []
    return [tuple(r) for r in read_all_any(
        "feedback_internal_sync_page", (after_id, int(limit)))]


def feedback_apply_statuses(pairs: list[tuple]) -> int:
    """批量回写 [(status, id)]，单事务（`_any_tx`），返回执行条数。

    原内部联动在同一个 `db_lock` 里逐行 UPDATE、末尾统一 commit；这里用跨域
    多语句事务原语保持同一原子口径（异常整体回滚，不留半批）。语句无
    is_deleted 守卫（原语句也没有），逐字照抄。
    """
    todo = [(status, fid) for status, fid in (pairs or [])]
    if not todo:
        return 0
    done = 0
    with _any_tx() as c:
        for status, fid in todo:
            c.execute(_any_sql("feedback_internal_set_status"), (status, fid))
            done += 1
    return done


# ---------- 反馈 → Issue 转换（api/feedback_issue_converter.py；任意拓扑） ----------
# user_feedback 归本域。原实现从 api 进程主库直发「读待转换队列 + 组内逐行回写」，
# 三库拆分后 api 进程库没有该表（视图 0）→ `_fetch_pending` 抛 1146 被
# `feedback_reconcile_loop` 的 except 吞掉：转换器每轮空转，反馈永远变不成 Issue，
# 且日志只有一条 reconcile failed，看不出根因。
# 这里只交出「取哪些行」与「回写哪几列」，幂等分组 / 路由 / 正文组装仍留在调用方。


def feedback_pending_conversions(limit: int) -> list[tuple]:
    """待转换反馈行，16 列元组，列序与原 `_fetch_pending` 逐字一致。

    列序 `(id, repo_key, task_id, agent_type, skill_name, skill_scope, title,
    description, fail_summary, event_seq, issue_id, issue_number, feedback_kind,
    source, username)`（调用方按下标解包）。

    入选口径逐字照抄原语句：`issue_url=''`（未转换）、`is_deleted=0`、未挂内部
    `issue_id`（已挂单的行其内部 Issue 即转换目标，不参与建单），且 `source='agent'`
    或 `source='user'` 且 `COALESCE(repo_key,'')!=''`（Issue #673：纯意见类用户反馈
    无仓库上下文，跳过不转换）。官方支路例外（`feedback_routes_to_official`）：
    `source='agent'` 且 `skill_scope='official'` 或 `feedback_kind ∈ {cli, platform}`
    的转换目标是官方技能仓的新单，内部 `issue_id` 只是任务归属，即使带内部
    `issue_id` 仍入队建官方单。**不按 status / username 过滤**，
    也不加 agent_type 过滤。`limit` 直接进 SQL 的 `LIMIT ?`（不在这里截断；
    `0` 取空、负值与 SQLite 口径一致 = 不设上限，保持与原语句同义）。
    """
    return [tuple(r) for r in read_all_any("feedback_pending_rows", (int(limit),))]


def feedback_mark_converted(items: list[tuple]) -> int:
    """批量回写 `[(issue_url, issue_number, converted_at, id)]`，单事务，返回影响行数。

    原实现是「同一把 db_lock 里逐行 UPDATE、末尾一次 commit」——组内多行要么全写、
    要么全不写（同组共用同一个 Issue，半批会让同组行分属不同 Issue）。这里用
    `_any_tx()` 保持该原子口径：自有 DSN 走独立非 autocommit 连接，单库 / 测试
    拓扑走进程主库 + db_lock。

    `WHERE id=? AND issue_url=''` 守卫逐字保留：并发 / 重放时已转换的行不会被覆盖
    （影响行数为 0，调用方据此感知，但原实现的统计口径是「按组 +1」，交回调用方）。
    """
    todo = [tuple(it) for it in (items or [])]
    if not todo:
        return 0
    done = 0
    with _any_tx() as c:
        for url, number, converted_at, fid in todo:
            c.execute(_any_sql("feedback_mark_converted"), (url, number, converted_at, fid))
            # rowcount 读游标（pymysql 的 execute() 返回的是 int，取不到 .rowcount）
            done += int(getattr(c, "rowcount", 0) or 0)
    return done


def feedback_claim_row(claim_value: str, fid) -> bool:
    """把一行待转换反馈「占位」给当前 worker；抢到返回 True。

    单条条件 UPDATE（`WHERE id=? AND COALESCE(issue_url,'')=''`）+ rowcount 判定，
    在共享库的多进程 / 多机下是原子的：只有第一个 worker 能拿到这一行。
    各机各自独立库时该占位只在本库可见，此时防重复靠调用方的「同标题开放单探测」。
    """
    with _any_tx() as c:
        c.execute(_any_sql("feedback_claim_row"), (claim_value, fid))
        return int(getattr(c, "rowcount", 0) or 0) == 1


def feedback_release_claim(fid, prefix: str) -> int:
    """清掉本 worker 的占位（建单失败 / 过期回收），返回影响行数。"""
    with _any_tx() as c:
        c.execute(_any_sql("feedback_release_claim"), (fid, f"{prefix}%"))
        return int(getattr(c, "rowcount", 0) or 0)


def feedback_list_claims(prefix: str) -> list[tuple]:
    """当前占位行 `(id, issue_url)`：供调用方按占位里的时间戳判定是否过期。"""
    return [tuple(r) for r in read_all_any("feedback_list_claims", (f"{prefix}%",))]


def feedback_mark_converted_from_claim(items: list[tuple], prefix: str) -> int:
    """同 `feedback_mark_converted`，但守卫放宽为「空 或 本次占位」。

    `items` 为 `[(issue_url, issue_number, converted_at, id)]`。占位状态下回写若只认
    `issue_url=''`，单已建出来却永远记不上（占位挡着自己写），故单列一条语句。
    """
    todo = [tuple(it) for it in (items or [])]
    if not todo:
        return 0
    done = 0
    with _any_tx() as c:
        for url, number, converted_at, fid in todo:
            c.execute(_any_sql("feedback_mark_converted_from_claim"),
                      (url, number, converted_at, fid, f"{prefix}%"))
            done += int(getattr(c, "rowcount", 0) or 0)
    return done


def _now_utc_text() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def feedback_issue_quota_count(quota_key: str, window_start: str) -> int:
    """读当前窗口已用配额（0=该窗口还没建过同类单）。"""
    row = read_one_any("feedback_issue_quota_get",
                       (str(quota_key or ""), str(window_start or "")))
    return int(row[0] or 0) if row else 0


_QUOTA_ERR_WARN_AT = [0.0]
# 台账写失败告警限流间隔（秒）：10 分钟 = 2 个转换轮次（默认轮间隔 300s，
# 见 API.FEEDBACK_RECONCILE_INTERVAL）。取 2 轮是实测口径——单次抖动会跨过一轮，
# 而真故障（表只读/连接断）仍需在 10 分钟内以 WARNING 可见，不被逐行刷屏淹没。
_QUOTA_ERR_WARN_INTERVAL_S = 600


def feedback_issue_quota_acquire(quota_key: str, window_start: str, limit: int) -> str:
    """原子占一个配额位，返回三态：'ok'（占到，可建单）/ 'throttled'（窗口内已达
    上限，应限流）/ 'error'（台账写失败，调用方按 fail-closed 跳过本行留待下轮）。

    `UPDATE ... WHERE cnt<?` 单语句自增是跨进程的原子闸：同一配额键并发时只有未达
    上限的那些能 rowcount=1，其余为 0。行不存在时先用 `INSERT OR IGNORE` 补 0 行
    （单语句原子，并发首建不会抛 1062/1213 —— 见该语句上方注释）。

    失败语义：台账写失败（锁等待、只读、连接抖动）不向上抛。抛出去会让整轮转换
    中止、已 claim 的行卡在 `pending:` 直到 TTL 过期，与「转换器空转 → 反馈积压」
    同构；这里收敛成 'error' 由调用方逐行跳过，本轮其它组照常建单。
    """
    limit = int(limit or 0)
    if limit <= 0:
        return "ok"
    key = str(quota_key or "")
    window = str(window_start or "")
    now = _now_utc_text()
    try:
        exec_any("feedback_issue_quota_insert", (key, window, now))
        return "ok" if exec_any("feedback_issue_quota_bump",
                                (now, key, window, limit)) > 0 else "throttled"
    except Exception as e:  # noqa: BLE001 - 台账故障按 fail-closed 降级，不能抛穿整轮
        import time as _time
        if _time.time() - _QUOTA_ERR_WARN_AT[0] >= _QUOTA_ERR_WARN_INTERVAL_S:
            _QUOTA_ERR_WARN_AT[0] = _time.time()
            log.warning(f"feedback_issue_quota_acquire failed (key={key}): {e}")
        return "error"


def feedback_issue_quota_release(quota_key: str, window_start: str) -> int:
    """回滚一次占位（建单失败时调用）：cnt>0 才减，避免把计数打成负数。"""
    return int(exec_any("feedback_issue_quota_release",
                       (_now_utc_text(), str(quota_key or ""),
                        str(window_start or ""))) or 0)


def feedback_issue_quota_ready() -> bool:
    """台账是否可用（迁移已收敛）：表在、`user_feedback.conversion_state` 在。

    供转换器做启动期 fail-closed 自检：迁移未执行时它必须 ERROR 告警并停摆，
    而不是每轮抛 1054 被吞成「0 产出」的静默空转（QA C3）。
    """
    try:
        read_one_any("feedback_quota_probe_table", ())
        read_one_any("feedback_quota_probe_column", ())
        return True
    except Exception as e:  # noqa: BLE001 - 探针必须吞掉驱动层异常并回报「不可用」
        log.debug(f"feedback_issue_quota_ready: probe failed: {e}")
        return False


def feedback_issue_quota_purge(window_before: str) -> int:
    """清掉早于给定窗口的配额行（保留期由调用方按配置算出，防表无限增长）。"""
    return int(exec_any("feedback_issue_quota_purge", (str(window_before or ""),)) or 0)


def feedback_mark_throttled(row_ids, claim_prefix: str, handler: str = "feedback-dedupe",
                            remark: str = "") -> int:
    """把被限流跳过的反馈行标记 `conversion_state='throttled'`（同时清占位）。

    行留在库里（可查、可统计），但不再进入待转换队列；占位被清掉而不是留成
    `pending:`，避免 10 分钟后被 stale-claim 回收又扫一遍。
    """
    todo = [rid for rid in (row_ids or [])]
    if not todo:
        return 0
    now = _now_utc_text()
    done = 0
    with _any_tx() as c:
        for rid in todo:
            c.execute(_any_sql("feedback_mark_throttled"),
                      (str(handler or ""), str(remark or ""), now, rid,
                       f"{claim_prefix}%"))
            done += int(getattr(c, "rowcount", 0) or 0)
    return done


def feedback_set_defect_fingerprint(row_ids, fingerprint: str) -> int:
    """把缺陷指纹落到反馈行（排障/统计；不改变入选口径）。"""
    fp = str(fingerprint or "")
    if not fp:
        return 0
    done = 0
    with _any_tx() as c:
        for rid in (row_ids or []):
            c.execute(_any_sql("feedback_set_defect_fp"), (fp, rid))
            done += int(getattr(c, "rowcount", 0) or 0)
    return done


def feedback_bump_convert_fail(fid) -> int:
    """累计一次「反馈 → Issue」转换失败轮次，返回累计值（Issue #3731）。

    失败原因（路由解析崩溃 / 无 bot token / 建单 400）都不该只留一条每 tick 的
    WARNING：计数落 `user_feedback.convert_fail_count`（跨 worker 共享库可见，
    admin 可查），调用方按阈值把日志升级为 ERROR。成功后由
    `feedback_mark_converted[_from_claim]` 在同一条 UPDATE 里清零。
    同事务「先自增再读回」，多 worker 并发时各自拿到自增后的值，不会互相覆盖。
    """
    with _any_tx() as c:
        c.execute(_any_sql("feedback_bump_convert_fail"), (fid,))
        c.execute(_any_sql("feedback_convert_fail_count"), (fid,))
        row = c.fetchone()
    return int(row[0] or 0) if row else 0

# ── 跨域异常类再导出（2026-11-18）──────────────────────────────────────────
# runtime 的 VCS providers（gitcode/gitee/gitlab/card_module）在调用上游 API 失败时
# 要抛/捕获与 mgmt repo_manager 同一套异常类型，调用方才能统一处理。此前直接
# from src.domains.mgmt.user.repo_manager import UpstreamAPIError，属跨域 import
# 别域内部实现。改为由 owner 域 public 提供类型，定义仍只在 repo_manager.py 一份。
from src.domains.mgmt.user.repo_manager import UpstreamAPIError  # noqa: E402

__all_error_exports__ = ("UpstreamAPIError",)

# ── 跨域函数原语（2026-11-18）──────────────────────────────────────────────
# runtime 的 engine（agent.py / service.py）与 routes/chat.py 此前直接
# `from src.domains.mgmt.user.db import ...` / `...auth.grape_account_db import ...`，
# 属跨域 import 别域内部实现（QA 顶层硬耦合清理项）。改为由 owner 域 public 提供
# 具名入口：调用方只依赖契约面，实现仍只有一份。


def task_token(task: dict) -> str:
    """取任务可用的 GitCode/GitHub token（含按需刷新）。

    原语实现见 mgmt.user.db.get_task_token（路径 A 的 bot token 优先，
    空则走路径 B 实时获取并自动刷新；按 repo_key 前缀分流 github / gitcode）。
    这里只做契约转发，不复制逻辑。
    """
    from src.domains.mgmt.user.db import get_task_token as _impl

    return _impl(task)


def grape_account_by_username(username: str) -> dict | None:
    """按用户名取 Grape 账号行（不存在返回 None）。"""
    from src.domains.mgmt.auth.grape_account_db import (
        get_grape_account_by_username as _impl,
    )

    return _impl(username)

def managed_repos_for_user(user_id: int, org_id: int = 0,
                           personal_org: bool = False) -> list[dict]:
    """某用户可见的托管仓库列表（JOIN user_repos；full_name 无前缀、repo_key 带前缀）。

    insight 的看板/搜索需要按用户列出托管仓库，此前直接
    `from src.domains.mgmt.user import db as user_db` 调内部函数（跨域硬耦合）。
    org_id 语义与内部实现一致：>0 按组织过滤，0 返回全部；personal_org=True 放宽
    个人组织口径（详见 mgmt.user.db.get_managed_repos 的说明）。
    """
    from src.domains.mgmt.user.db import get_managed_repos as _impl

    return _impl(user_id, org_id, personal_org)

# ── 跨域读/写原语：mgmt.user.db 高频面（2026-11-18）────────────────────────
# runtime / insight 有 165 处函数内 `from src.domains.mgmt.user.db import ...`
# （44 个文件），属跨域引别域内部实现。这里按调用次数把最高频的一批收敛为
# public 具名入口，调用方改成依赖契约面；实现仍只有 mgmt.user.db 一份。
#
# 转发体一律函数内 import：mgmt.user.db 自身在模块加载期会引用别域 public，
# 顶层 import 会把它拉进 import 环。


def meta_value(key: str) -> str:
    """读 meta 配置值（不存在返回空串）。"""
    from src.domains.mgmt.user.db import get_meta_value as _impl

    return _impl(key)


def set_meta_value(key: str, value: str):
    """写 meta 配置值（幂等 upsert）。"""
    from src.domains.mgmt.user.db import set_meta_value as _impl

    return _impl(key, value)


def repo_token_with_refresh(repo_key: str) -> str:
    """取仓库 VCS token（按需自动刷新）。"""
    from src.domains.mgmt.user.db import get_repo_token_with_refresh as _impl

    return _impl(repo_key)


def github_token(repo_key: str = "") -> str:
    """取 GitHub token（repo_key 为空时取全局）。"""
    from src.domains.mgmt.user.db import get_github_token as _impl

    return _impl(repo_key)


def skill_by_id(skill_id, *, raise_on_error: bool = False) -> dict | None:
    """按 id 取 skill 行。"""
    from src.domains.mgmt.user.db import get_skill_by_id as _impl

    return _impl(skill_id, raise_on_error=raise_on_error)


def repo_scene(repo_key: str) -> str:
    """取仓库所属 dev scene。"""
    from src.domains.mgmt.user.db import get_repo_scene as _impl

    return _impl(repo_key)


def default_fallback_scene(repo_key: str) -> str:
    """取「默认场景」开关可直接落地的兜底场景（不可用返回空串）。"""
    from src.domains.mgmt.user.db import get_default_fallback_scene as _impl

    return _impl(repo_key)


def scene_recommend_config(repo_key: str) -> dict:
    """读取仓库智能推荐配置（含 use_fallback_as_default 开关状态）。"""
    from src.domains.mgmt.user.db import get_scene_recommend_config as _impl

    return _impl(repo_key)


def resolve_skill_id(skill_name: str, owner_id: str = "", repo_key: str = "",
                     user_id: str | int = "", allow_user: bool = True) -> int:
    """按名称/归属解析 skill 的数值 id（allow_user=False 只认 repo→official）。"""
    from src.domains.mgmt.user.db import resolve_skill_id as _impl

    return _impl(skill_name, owner_id, repo_key, user_id, allow_user)


def all_bot_usernames() -> list[str]:
    """全部 bot 用户名（去重）。"""
    from src.domains.mgmt.user.db import get_all_bot_usernames as _impl

    return _impl()


def skill_path(skill_id) -> str:
    """skill 的物化路径。"""
    from src.domains.mgmt.user.db import get_skill_path as _impl

    return _impl(skill_id)


def server_base_url() -> str:
    """服务对外 base url。"""
    from src.domains.mgmt.user.db import get_server_base_url as _impl

    return _impl()

# 原名别名：让调用点的 `from ... import get_meta_value` 只需把模块路径换成
# src.domains.mgmt.public，函数名不变（批量收敛时改动面最小）。
get_meta_value = meta_value
get_repo_token_with_refresh = repo_token_with_refresh
get_github_token = github_token
get_skill_by_id = skill_by_id
get_repo_scene = repo_scene
get_default_fallback_scene = default_fallback_scene
get_scene_recommend_config = scene_recommend_config
get_all_bot_usernames = all_bot_usernames
get_skill_path = skill_path
get_server_base_url = server_base_url

# ── 跨域原语：mgmt.user.db 凭据 / bot token 面（2026-11-18 batch 2）─────────
# runtime 的 engine / vcs / routes / pipeline 有 24 处函数内
# `from src.domains.mgmt.user.db import <token 读取函数>`，属跨域引别域内部实现。
# 这里把这一批统一收敛成 public 具名入口，调用方只依赖契约面；实现仍只有一份。


def credential_list(user_id: "int | str", include_unreadable: bool = False,
                    read_only: bool = False) -> list[dict]:
    """某用户的凭据列表（kind 维度；不含历史旧复合键行）。"""
    from src.domains.mgmt.user.db import get_credentials as _impl

    return _impl(user_id, include_unreadable, read_only)


def gitcode_token(repo_key: str = "", user_id: str = "") -> str:
    """统一取 GitCode API token（内部走统一入口 + 自动刷新）。"""
    from src.domains.mgmt.user.db import get_gitcode_token as _impl

    return _impl(repo_key, user_id)


def repo_bot_token(repo_key: str = "") -> str:
    """仓库级 bot token（用户交互写操作用途，不含 agent session token）。"""
    from src.domains.mgmt.user.db import get_repo_bot_token as _impl

    return _impl(repo_key)


def repo_bot_token_no_global(repo_key: str) -> str:
    """仓库级 bot token（不含全局兜底）：服务端内部端点鉴权用。"""
    from src.domains.mgmt.user.db import get_repo_bot_token_no_global as _impl

    return _impl(repo_key)


def repo_token_for(repo_key: str) -> str:
    """仓库 token 统一读入口（provider 策略链 + 刷新）。"""
    from src.domains.mgmt.user.db import get_repo_token_for as _impl

    return _impl(repo_key)


def global_bot_token_for(provider: str) -> str:
    """任意平台的全局 bot token（meta key 按 provider 派生）。"""
    from src.domains.mgmt.user.db import get_global_bot_token_for as _impl

    return _impl(provider)


def global_bot_token_source(provider: str) -> str:
    """路径 A 全局 bot token 的实际来源（platform_row/meta/file/none，Issue #4351）。

    域外（api / runtime）判定「缺凭据」时用：不直连 `mgmt.user.db`。
    """
    from src.domains.mgmt.user.db import global_bot_token_source as _impl

    return _impl(provider)


def global_gitcode_bot_token() -> str:
    """全局 GitCode bot token（统一入口的向后兼容名）。"""
    from src.domains.mgmt.user.db import _get_global_bot_token as _impl

    return _impl()


def global_github_bot_token() -> str:
    """全局 GitHub bot token（平台行 → meta → 文件 fallback）。"""
    from src.domains.mgmt.user.db import get_global_github_bot_token as _impl

    return _impl()


def repo_credential_value(repo_key: str, cred_type: str) -> str:
    """读 grape_t_repo_credentials 单表值（已解密；空串=无值）。"""
    from src.domains.mgmt.user.db import get_repo_credential_value as _impl

    return _impl(repo_key, cred_type)


def repo_secret_decrypt(raw: str) -> str:
    """repo 凭据读侧统一解密（历史明文行原样返回，空串直通）。"""
    from src.domains.mgmt.user.db import _decrypt_repo_secret as _impl

    return _impl(raw)


def repo_secret_encrypt(plain: str) -> str:
    """repo 凭据写侧统一加密（空串直通）。

    供跨域写点使用（如 runtime 的 devops_agent_session.repo_gitcode_token），
    避免各域自拼 `_encrypt_repo_secret` 造成编码口径漂移。
    """
    from src.domains.mgmt.user.db import _encrypt_repo_secret as _impl

    return _impl(plain)


# 原名别名：调用点只换模块路径，函数名与 `as` 别名一律不动。
get_credentials = credential_list
get_gitcode_token = gitcode_token
get_repo_bot_token = repo_bot_token
get_repo_bot_token_no_global = repo_bot_token_no_global
get_repo_token_for = repo_token_for
get_global_bot_token_for = global_bot_token_for
_get_global_bot_token = global_gitcode_bot_token
get_global_github_bot_token = global_github_bot_token
get_repo_credential_value = repo_credential_value
_decrypt_repo_secret = repo_secret_decrypt
get_task_token = task_token


# ── 跨域原语：mgmt.user 组织 / 仓库 / host 读取面（2026-11-18 batch 3）───────
# insight 的 observability/routes、runtime 的 pipeline/im/routes/vcs 共 35 处函数内
# `from src.domains.mgmt.user.{db,org_db,repo_manager} import <读函数>`，属跨域引
# 别域内部实现。这里把这一批收敛成 public 具名入口（实现仍只有 mgmt.user 一份）。
# is_org_personal / get_org_id_by_repo_key 在 mgmt.user.org_db，其余在 mgmt.user.db，
# github_req 在 mgmt.user.repo_manager。


def is_org_personal(org_id) -> bool:
    """组织是否为个人组织（个人组织不隔离其他个人组织）。"""
    from src.domains.mgmt.user.org_db import is_org_personal as _impl

    return _impl(org_id)


def is_org_personal_read(org_id) -> bool:
    """组织是否为个人组织（只读免锁通道，供请求读路径使用）。"""
    from src.domains.mgmt.user.org_db import is_org_personal_read as _impl

    return _impl(org_id)


def get_org_id_by_repo_key(repo_key: str) -> str:
    """按 repo_key 取所属组织 id（无归属返回空串）。"""
    from src.domains.mgmt.user.org_db import get_org_id_by_repo_key as _impl

    return _impl(repo_key)


# ── 组织仓库可见性（Issue #6981 · ORG-02）──────────────────────────────────
# 读可见 = user_repos ∪ 本人所属组织托管仓；写权限不由此推导。实现归
# src.domains.mgmt.repo_visibility，api 域的仓库闸门与路由共享这一份判据。

def member_org_ids(user_id) -> set:
    """本人实际是成员的组织 id 集合。"""
    from src.domains.mgmt.repo_visibility import member_org_ids as _impl

    return _impl(user_id)


def org_managed_repos(user_id, org_id: str = "") -> list[dict]:
    """本人所属组织下的托管仓库（团队作用域严格隔离）。"""
    from src.domains.mgmt.repo_visibility import org_managed_repos as _impl

    return _impl(user_id, org_id)


def repo_readable_by_membership(user_id, repo_key: str) -> bool:
    """仓库是否因本人所属组织而可读。"""
    from src.domains.mgmt.repo_visibility import repo_readable_by_membership as _impl

    return _impl(user_id, repo_key)


def has_user_repo_relation(user_id, repo_key: str) -> bool:
    """user_repos 是否存在该仓库关系行（写权威的既有基线）。"""
    from src.domains.mgmt.repo_visibility import has_user_repo_relation as _impl

    return _impl(user_id, repo_key)


def visible_repo_keys(user_id, org_id: str = "") -> list[str]:
    """读可见的仓库 key 集合（user_repos ∪ 所属组织托管仓）。"""
    from src.domains.mgmt.repo_visibility import visible_repo_keys as _impl

    return _impl(user_id, org_id)


def get_user_repos(user_id: int, org_id: int = 0) -> list[dict]:
    """某用户可见的仓库行（user_repos 视角）。"""
    from src.domains.mgmt.user.db import get_user_repos as _impl

    return _impl(user_id, org_id)


def get_managed_repos(user_id: int, org_id: int = 0, personal_org: bool = False) -> list[dict]:
    """某用户可见的托管仓库（full_name 无前缀、repo_key 带前缀）。"""
    from src.domains.mgmt.user.db import get_managed_repos as _impl

    return _impl(user_id, org_id, personal_org)


def list_owned_managed_repos(owner_names: list[str]) -> list[str]:
    """已托管且 `repo_owner` 命中给定账号名的仓库 key（`user_repos` 缓存缺失时的兜底归属）。

    背景：`user_repos` 是 VCS 同步出来的缓存，同步失败/仓库从没进过用户列表时，
    本人名下的托管仓库会**在可见性口径里凭空消失**（告警、可观测性全跟着看不见）。
    托管关系本身（`managed_repos`）才是硬事实，这里只按 owner 归属补这一层。
    """
    from src.domains.mgmt.user.db import list_owned_managed_repos as _impl

    return _impl(owner_names)


def webhook_state(repo_key: str) -> str:
    """仓库 webhook 三态（Issue #4241）：ok / stale / absent / unknown。

    纯本地判定（落盘注册地址 vs 当前权威 get_webhook_url 前缀），零远程调用——
    insight 域仪表盘健康检查经此取值，不直连 managed_repos。
    """
    from src.domains.mgmt.user.db import webhook_state as _impl

    return _impl(repo_key)


def dispatch_user_id_mode() -> str:
    """派发身份开关（off/shadow/on，默认 on）——Issue #21 第 2 步。"""
    from src.domains.mgmt.auth.dispatch_identity import current_mode

    return current_mode().value


def dispatch_identity(*, task_user_id="", account_name="", actor_name=""):
    """派发侧认人（跨域消费者用）：返回 `DispatchIdentity` 值对象。

    只有 `identity.applies` 为真（mode=on 且 id 非空）才写库/取令牌；
    shadow（显式）只记观测日志，off 静默。
    """
    from src.domains.mgmt.auth.dispatch_identity import dispatch_identity as _impl

    return _impl(task_user_id=task_user_id, account_name=account_name,
                 actor_name=actor_name)


def resolve_actor_user_id(*, task_user_id="", account_name="", actor_name=""):
    """「这次该用谁的身份」纯解析（mode 只进结果，不决定是否生效）。"""
    from src.domains.mgmt.auth.dispatch_identity import resolve_identity as _impl

    return _impl(task_user_id=task_user_id, account_name=account_name,
                 actor_name=actor_name)


def user_can_access_repo(user_id, repo_key: str) -> bool:
    """宿主域能力：某用户是否可见（有权限的）某仓库。

    「用户 → 仓库可见性」的判定归 mgmt 域所有，其它域（runtime / insight）一律通过本契约
    取值，不自己 JOIN managed_repos / user_repos（3库4进程：跨域只走 public）。
    口径 = get_managed_repos(user_id) 含目标 repo_key（JOIN user_repos，成员也算可见）；
    user_id 缺失、查询异常一律 False（宁拒勿放）。
    """
    uid = str(user_id or "").strip()
    rk = str(repo_key or "").strip()
    if not uid or not rk:
        return False
    try:
        return any((r.get("repo_key") or "") == rk
                   for r in (get_managed_repos(uid) or []))
    except Exception:  # noqa: BLE001 - 判定不出可见性按无权处理
        return False


def get_host_user_id(repo_key: str):
    """仓库 host 用户 id（D105 后为 UUID TEXT，按字符串判定）。"""
    from src.domains.mgmt.user.db import get_host_user_id as _impl

    return _impl(repo_key)


def credential_workflows_write(user_id: str, provider: str):
    """该用户在某 VCS provider 上的 workflow 写能力（True/False/None=未知）。"""
    from src.domains.mgmt.user.repo_manager import credential_workflows_write as _impl

    return _impl(user_id, provider)


def github_token_scopes(token: str):
    """探测 GitHub token 的 OAuth scope 集合（None 表示未知）。"""
    from src.domains.mgmt.user.repo_manager import get_github_token_scopes as _impl

    return _impl(token)


def workflow_token_scopes(provider: str, token: str):
    """Issue #6174：探测某平台 token 的 scope 集合（None = 未登记探测器/未知）。

    推送预检（runtime 域）经本端口取 scope，调用点只传 provider、不判断平台名。
    """
    from src.domains.mgmt.user.repo_manager import (
        probe_workflow_token_scopes as _impl,
    )

    return _impl(provider, token)


def repo_requires_workflow_write(repo_key: str) -> bool:
    """Issue #6174：仓库级 workflow 需求开关（rc 数据行，默认 False）。"""
    from src.domains.mgmt.user.repo_manager import (
        repo_requires_workflow_write as _impl,
    )

    return _impl(repo_key)


def workflow_probe_token(repo_key: str) -> str:
    """Issue #6174：取推送链路实际令牌用于 scope 探测（空串=未知/无凭据）。"""
    from src.domains.mgmt.user.repo_manager import workflow_probe_token as _impl

    return _impl(repo_key)


def workflows_capability_for_credential(repo_key: str, provider: str,
                                        credential_source: str = "",
                                        user_id: str = "") -> dict:
    """Issue #6174：按本次换发凭据档位读 workflow 写能力（三态，不换 token）。

    ``user_id`` 仅 session_user 档使用（读会话用户自己的能力位），见实现侧说明。
    """
    from src.domains.mgmt.user.repo_manager import (
        workflows_capability_for_credential as _impl,
    )

    return _impl(repo_key, provider, credential_source, user_id=user_id)


def get_node_by_tag(scene_id: str, tag: str, repo_key: str = "",
                    user_id: int = 0):
    from src.domains.mgmt.pipeline_config import get_node_by_tag as _impl
    return _impl(scene_id, tag, repo_key=repo_key, user_id=user_id)


def resolve_skill_dispatch(skill_name: str, skill_id: int = 0, repo_key: str = "",
                           user_id: "str | int" = "", scene_id: str = "",
                           node_tag: str = "", agent_type: str = "",
                           allow_user: bool = False) -> dict:
    """派发技能解析：skill_id 权威直查 → 名字降级（repo→official，Issue #3789）。"""
    from src.domains.mgmt.user.db import resolve_skill_dispatch as _impl

    return _impl(skill_name, skill_id, repo_key, user_id, scene_id, node_tag,
                 agent_type, allow_user)


def skill_dispatch_binding_error() -> type:
    """技能派发绑定错档异常类型（跨域入口）。runtime 只经本入口取该类型做 except 判定。"""
    from src.domains.mgmt.user.db import SkillDispatchBindingError as _impl

    return _impl


def get_browser_callback_url() -> str:
    """浏览器面回调 base url（附件等外链用）。"""
    from src.domains.mgmt.user.db import get_browser_callback_url as _impl

    return _impl()


def github_req(method: str, url: str, token: str = "", body: dict | None = None):
    """GitHub REST 请求（Bearer token；失败抛异常）。"""
    from src.domains.mgmt.user.repo_manager import _github_req as _impl

    return _impl(method, url, token, body)


# 原名别名：调用点只换模块路径，函数名与 `as` 别名一律不动。
_github_req = github_req


# --- 跨域 import 收敛 batch：mgmt.user.db 转发面（调用方只换模块路径，函数名不动）---

def get_host_detail(repo_key: str) -> Any:
    """取仓库 host（部署）详情。"""
    from src.domains.mgmt.user.db import get_host_detail as _impl

    return _impl(repo_key)


def get_host_failure(repo_key: str) -> Any:
    """未注册仓库的托管失败诊断（Issue #5472；None=无记录）。"""
    from src.domains.mgmt.user.db import get_host_failure as _impl

    return _impl(repo_key)


def upsert_host_failure(repo_key: str, status: str = "", step: str = "",
                        error: str = "", provider: str = "") -> bool:
    """写未注册仓库托管失败诊断（Issue #5472）。"""
    from src.domains.mgmt.user.db import upsert_host_failure as _impl

    return _impl(repo_key, status, step, error, provider)


def set_host_status(repo_key: str, status: str = '', step: str = '', error: str = '') -> Any:
    """写仓库 host 部署状态。"""
    from src.domains.mgmt.user.db import set_host_status as _impl

    return _impl(repo_key, status, step, error)


def managed_webhook_id(repo_key: str) -> Any:
    """取仓库绑定的管理 webhook id。"""
    from src.domains.mgmt.user.db import _get_managed_webhook_id as _impl

    return _impl(repo_key)


def is_server_base_url_configured() -> Any:
    """server base url 是否已配置。"""
    from src.domains.mgmt.user.db import is_server_base_url_configured as _impl

    return _impl()


def get_server_base_url_warning() -> Any:
    """server base url 配置告警文案（空=无告警）。"""
    from src.domains.mgmt.user.db import get_server_base_url_warning as _impl

    return _impl()


def get_worker_connect_url() -> Any:
    """worker 连接地址。"""
    from src.domains.mgmt.user.db import get_worker_connect_url as _impl

    return _impl()


def get_business_api_url() -> Any:
    """业务 API base url。"""
    from src.domains.mgmt.user.db import get_business_api_url as _impl

    return _impl()


def get_url_split_warning() -> Any:
    """多入口 URL 不一致告警文案（空=无告警）。"""
    from src.domains.mgmt.user.db import get_url_split_warning as _impl

    return _impl()


def invalidate_global_bot_cache() -> Any:
    """失效全局 bot 用户名缓存。"""
    from src.domains.mgmt.user.db import _invalidate_global_bot_cache as _impl

    return _impl()


def is_known_engine_name(name: str) -> Any:
    """是否为已登记引擎名。"""
    from src.domains.mgmt.user.db import is_known_engine_name as _impl

    return _impl(name)


def get_skill_object_key(skill_id) -> Any:
    """取技能对象存储 key。"""
    from src.domains.mgmt.user.db import get_skill_object_key as _impl

    return _impl(skill_id)


def engine_ref_snapshot(runtime_id: int, pool_engine_ids: str = '') -> Any:
    """引擎引用快照（JSON 友好）。"""
    from src.domains.mgmt.user.db import engine_ref_snapshot as _impl

    return _impl(runtime_id, pool_engine_ids)


def get_host_vcs_username(repo_key: str, provider: str = '') -> Any:
    """取仓库 host 的 VCS 用户名。"""
    from src.domains.mgmt.user.db import get_host_vcs_username as _impl

    return _impl(repo_key, provider)


def get_global_bot_usernames_for(provider: str) -> Any:
    """取该 provider 下全局 bot 用户名列表。"""
    from src.domains.mgmt.user.db import get_global_bot_usernames_for as _impl

    return _impl(provider)


def get_global_bot_account_identity(provider: str, username: str) -> Any:
    """取全局 bot 登记名的**凭据账号事实**（username + id/type，Issue #7136）。

    返回 ``{username, id, type, verified, id_source}``：
    - ``id``：凭据 ``GET /user`` 的账号 id（登记记录本身不存 id，来源标 ``id_source
      = "credential"``——id 属于凭据账号，登记名与凭据账号同名时才成立）；
    - ``type``：**只取平台上报的账号类型**，不合成。登记名由凭据 ``login`` 派生，因此
      「登记名 == 凭据 login」恒真、不含任何 bot 事实；按名字产出 bot 结论等于按用户名
      判 bot。归属判定在消费侧按账号 id 做；
    - ``verified``：登记名与凭据账号同名（登记有效），**不是**「确认是 bot」；
    - 登记名与凭据账号不同名 → ``{username, type: "user", verified: False}``，不回填
      对方账号 id（记录不得混用两个账号的 id）；
    - ``None``：无凭据/网络/权限异常，调用方 fail-open 不误拦。

    各异常分支都留 ``log.debug``（只记 provider/username 与异常类型，不记 token）：
    否则「探测失败」与「无凭据」在上层同形，同名属主被静默放行且不可归因。
    """
    from src.domains.mgmt.user.db import get_global_bot_token_for as _token_for

    try:
        token = _token_for(provider) or ""
    except Exception as e:  # noqa: BLE001 - 取凭据失败按「无凭据」fail-open
        log.debug(f"global bot identity: token lookup failed "
                  f"(provider={provider} username={username}): {type(e).__name__}: {e}")
        return None
    if not token:
        log.debug(f"global bot identity: no bot token configured "
                  f"(provider={provider} username={username})")
        return None
    try:
        from src.domains.mgmt.vcs.factory import create_provider

        info = create_provider(provider).verify_token(token) or {}
    except Exception as e:  # noqa: BLE001 - 探测失败 fail-open（上层按不可确认缓存）
        log.debug(f"global bot identity: verify_token failed "
                  f"(provider={provider} username={username}): {type(e).__name__}: {e}")
        return None
    if not isinstance(info, dict):
        log.debug(f"global bot identity: unexpected verify_token payload "
                  f"(provider={provider} username={username} type={type(info).__name__})")
        return None
    login = str(info.get("login") or info.get("username") or "").strip()
    acc_id = str(info.get("id") or info.get("user_id") or "").strip()
    acc_type = str(info.get("type") or info.get("account_type") or "").strip().lower()
    if not login:
        log.debug(f"global bot identity: credential login missing "
                  f"(provider={provider} username={username})")
        return None
    if login.lower() == str(username or "").strip().lower():
        return {"username": username, "id": acc_id, "type": acc_type,
                "verified": True, "id_source": "credential"}
    log.debug(f"global bot identity: registered name differs from credential login "
              f"(provider={provider} username={username} login={login})")
    return {"username": username, "type": "user", "verified": False}


def get_owner_account_identity(provider: str, owner: str, repo: str = '') -> Any:
    """owner 段的账号事实（id/type/是否本仓属主），不可判定返回 None（Issue #7136）。"""
    from src.domains.mgmt.vcs.owner_identity import resolve_owner_account as _impl

    return _impl(provider, owner, repo)


def get_runtime_id_by_engine_uid(engine_uid: str) -> Any:
    """按 engine_uid 取 runtime 主键。"""
    from src.domains.mgmt.user.db import get_runtime_id_by_engine_uid as _impl

    return _impl(engine_uid)


def resolve_official_checker_skill(agent_type: str) -> Any:
    """解析官方 checker 技能。"""
    from src.domains.mgmt.user.db import resolve_official_checker_skill as _impl

    return _impl(agent_type)


def list_scene_market(q: str = '', category_id: int = 0, sort: str = 'latest', featured_only: int = 0, limit: int = 0, page: int = 1, page_size: int = 20, scope: str = '', repo_key: str = '', user_id: int = 0, cat_l1_id: int = 0, cat_l2_id: int = 0) -> Any:
    """场景市场列表（分页）。"""
    from src.domains.mgmt.user.db import list_scene_market as _impl

    return _impl(q, category_id, sort, featured_only, limit, page, page_size, scope, repo_key, user_id, cat_l1_id, cat_l2_id)


def get_all_managed_repos() -> Any:
    """全部托管仓库。"""
    from src.domains.mgmt.user.db import get_all_managed_repos as _impl

    return _impl()


def remove_managed_repo(repo_key: str) -> Any:
    """删除托管仓库登记行。"""
    from src.domains.mgmt.user.db import remove_managed_repo as _impl

    return _impl(repo_key)


def get_credential(user_id: 'int | str', provider: str, kind: str = '', diagnostics: 'dict | None' = None) -> Any:
    """取用户凭据（诊断体可选）。"""
    from src.domains.mgmt.user.db import get_credential as _impl

    return _impl(user_id, provider, kind, diagnostics)


def get_skill_hash_by_key(skill_name: str, scope: str, owner_id: str = '') -> Any:
    """按 name+scope(+owner) 取技能内容 hash。"""
    from src.domains.mgmt.user.db import get_skill_hash_by_key as _impl

    return _impl(skill_name, scope, owner_id)


def get_skill_hashes_by_name_scope(skill_name: str, scope: str) -> Any:
    """按 name+scope 取多份技能 hash。"""
    from src.domains.mgmt.user.db import get_skill_hashes_by_name_scope as _impl

    return _impl(skill_name, scope)


def get_skill_hash_by_id(skill_id: int) -> Any:
    """按技能主键取内容 hash。"""
    from src.domains.mgmt.user.db import get_skill_hash_by_id as _impl

    return _impl(skill_id)


def get_skill_content_hash(skill_name: str, scope: str = 'official') -> Any:
    """取技能内容 hash（默认 official 域）。"""
    from src.domains.mgmt.user.db import get_skill_content_hash as _impl

    return _impl(skill_name, scope)


def update_skill_content_hash(skill_id: int, content_hash: str, file_path: str = '') -> Any:
    """更新技能内容 hash。"""
    from src.domains.mgmt.user.db import update_skill_content_hash as _impl

    return _impl(skill_id, content_hash, file_path)


def list_temp_uploaded_files_before(hours: int = 24) -> Any:
    """列出 N 小时前的临时上传文件。"""
    from src.domains.mgmt.user.db import list_temp_uploaded_files_before as _impl

    return _impl(hours)


def hard_delete_uploaded_file(file_id: int) -> Any:
    """硬删除上传文件记录。"""
    from src.domains.mgmt.user.db import hard_delete_uploaded_file as _impl

    return _impl(file_id)


def invalidate_user_repos(user_id: 'str | int') -> Any:
    """失效用户仓库缓存。"""
    from src.domains.mgmt.user.db import invalidate_user_repos as _impl

    return _impl(user_id)


# 原名别名：下划线内部名保持可用（调用点零改动）。
_get_managed_webhook_id = managed_webhook_id
_invalidate_global_bot_cache = invalidate_global_bot_cache


# ── 账号/身份/审计面：跨域（runtime、platform）只读+审计写契约 ──────────────
# 归属说明：grape_accounts / external_identities / unified_user_mapping / audit_log
# 均归 mgmt 域；外域只经下列转发函数读取，不再直连 mgmt.auth.* 内部模块。
def get_grape_account_by_id(user_id: 'str | int') -> Any:
    """按主键取 grape 账号（dict | None）。"""
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id as _impl

    return _impl(user_id)


def get_grape_account_by_id_read(user_id: 'str | int') -> Any:
    """按主键取 grape 账号（只读免锁通道，供请求读路径使用）。"""
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id_read as _impl

    return _impl(user_id)


def get_grape_account_by_username(username: str) -> Any:
    """按用户名取 grape 账号（dict | None）。"""
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username as _impl

    return _impl(username)


def get_user_identities(grape_user_id: 'str | int', strict: bool = False) -> list:
    """取账号的外部身份绑定列表。"""
    from src.domains.mgmt.auth.grape_account_db import get_user_identities as _impl

    return _impl(grape_user_id, strict)


def list_platform_links(grape_user_id: 'str | int', strict: bool = False,
                        read_only: bool = False) -> list:
    """取账号的平台登录名绑定列表。"""
    from src.domains.mgmt.auth.grape_account_db import list_platform_links as _impl

    return _impl(grape_user_id, strict, read_only)


def resolve_user_id_by_platform_login(provider: str, platform_login: str) -> Any:
    """按 provider + 平台登录名反查 grape user_id。"""
    from src.domains.mgmt.auth.grape_account_db import resolve_user_id_by_platform_login as _impl

    return _impl(provider, platform_login)


def has_refresh_token(user_id: 'str | int', provider: str) -> bool:
    """账号在该 provider 上是否持有 refresh token。"""
    from src.domains.mgmt.auth.grape_account_db import _has_refresh_token as _impl

    return _impl(user_id, provider)


def get_repo_admin_identity(user: dict, repo_key: str) -> Any:
    """取用户在该仓库的管理员平台身份（dict | None）。"""
    from src.domains.mgmt.auth.repo_roles import get_repo_admin_identity as _impl

    return _impl(user, repo_key)


def log_audit(event_type: str, user_id: 'str | int' = 0, operator_id: 'str | int' = 0,
              ip: str = '', detail: 'dict | None' = None) -> None:
    """写审计日志（哈希链）。"""
    from src.domains.mgmt.auth.audit import log_audit as _impl

    return _impl(event_type, user_id=user_id, operator_id=operator_id, ip=ip, detail=detail)


def encrypt(plaintext: str) -> str:
    """凭据加密（mgmt 持密钥）。"""
    from src.domains.mgmt.auth.credential_crypto import encrypt as _impl

    return _impl(plaintext)


def decrypt(encrypted: str) -> str:
    """凭据解密（mgmt 持密钥）。"""
    from src.domains.mgmt.auth.credential_crypto import decrypt as _impl

    return _impl(encrypted)


def list_providers() -> list[str]:
    """已配置的认证 provider 列表。"""
    from src.domains.mgmt.auth.providers import list_providers as _impl

    return _impl()


def invalidate_provider_cache() -> None:
    """失效 provider 缓存。"""
    from src.domains.mgmt.auth.providers import invalidate_provider_cache as _impl

    return _impl()


# 原名别名：下划线内部名保持可用（调用点零改动）。
_has_refresh_token = has_refresh_token


# ─────────────────────────────────────────────────────────────────────────────
# 路由层判定口径复用（内部 routes/*.py → public 转发）
#
# 这些符号是 mgmt **Web 路由里的判定/口径函数**，不是查询面。runtime / insight 侧
# 需要与路由完全同源的实现（否则同一业务出现两套判定 → 静默漂移），故以转发函数
# 收敛到 public；转发体一律函数内 import，避免内部模块加载期反向引别域 public 成环。
# ─────────────────────────────────────────────────────────────────────────────


def filter_repos(user_id: int, repos: list[dict], org_id: int = 0) -> list[dict]:
    """按用户身份 + 组织隔离过滤仓库列表（与 /repos/member 同源）。"""
    from src.domains.mgmt.routes.repos import _filter_repos as _impl

    return _impl(user_id, repos, org_id=org_id)


def check_repo_member(user: dict, repo_key: str) -> None:
    """校验知识读取权限；无权限抛 HTTPException(403)（会话 token 走仓库作用域）。"""
    from src.domains.mgmt.routes.knowledge import _check_repo_member as _impl

    return _impl(user, repo_key)


def resolve_repo_key(repo: str) -> str:
    """把前端 owner/repo 解析为 managed 表里实际使用的 repo_key（含平台前缀）。"""
    from src.domains.mgmt.routes.knowledge import _resolve_repo_key as _impl

    return _impl(repo)


async def dispatch_finding_core(exec_id: int, finding_id: str,
                                title: str = "", description: str = "",
                                scene_id: str = "", user: dict = None,
                                dedup_confirmed: bool = False,
                                dedup_confirmed_by: str = "") -> dict:
    """派发 autopilot finding（Web 路由与飞书 /finding-dispatch 共用口径）。

    语义错误抛 HTTPException（404/409/400），由调用方捕获转回复卡；返回 JSON 友好 dict。
    """
    from src.domains.mgmt.routes.autopilot import _dispatch_finding_core as _impl

    return await _impl(exec_id, finding_id, title=title, description=description,
                       scene_id=scene_id, user=user,
                       dedup_confirmed=dedup_confirmed,
                       dedup_confirmed_by=dedup_confirmed_by)


def sync_agent_tags(rid: int) -> None:
    """engine_capabilities 变更后回写 agent_runtimes.agent_tags（派生缓存，幂等）。

    原实现带一个未使用的 cursor 形参（历史回落残留），public 面不再暴露游标。
    """
    from src.domains.mgmt.routes.settings import _sync_agent_tags as _impl

    return _impl(rid, None)


def max_content_bytes() -> int:
    """知识正文大小上限（字节，由 KNOWLEDGE_MAX_CONTENT_BYTES 派生并钳制）。"""
    from src.domains.mgmt.routes.knowledge import MAX_CONTENT_BYTES as _impl

    return int(_impl)


def format_content_limit(limit_bytes: int) -> str:
    """把字节上限格式化为可读 KB/MB 文案（报错口径统一）。"""
    from src.domains.mgmt.routes.knowledge import _format_content_limit as _impl

    return _impl(limit_bytes)


def content_limit_config_hint() -> str:
    """知识正文超限报错里追加的配置方法提示文案。"""
    from src.domains.mgmt.routes.knowledge import _CONTENT_LIMIT_CONFIG_HINT as _impl

    return _impl


# 原名别名：调用点只换模块路径，函数名与 as 别名零改动。
_filter_repos = filter_repos
_check_repo_member = check_repo_member
_resolve_repo_key = resolve_repo_key
_dispatch_finding_core = dispatch_finding_core


def has_user_repo_row(user_id: "int | str", repo_key: str) -> bool:
    """Boolean: user_repos has a row for (user_id, repo_key) (Issue #4962 existence check).

    A11 整改：runtime 处置权限闸经 public 跨域读 mgmt user_repos 表，
    不直连 mgmt.user.db。任意拓扑：自有 DSN 走 mgmt 连接，单库回落进程主库。
    """
    rk = str(repo_key or "").strip()
    if not rk:
        return False
    with _any_cursor() as c:
        c.execute("SELECT 1 FROM user_repos WHERE user_id=? AND repo_key=? LIMIT 1",
                  (user_id, rk))
        return bool(c.fetchone())


# ---- 场景/流水线配置（pipeline_config 收口） ----

def pipeline_config(scene_id: str = "default", repo_key: str = "", use_cache: bool = True) -> dict:
    """取仓库场景的流水线配置（{name, display_name, nodes, onboarding, ...}）。"""
    from src.domains.mgmt.pipeline_config import get_pipeline_config as _impl

    return _impl(scene_id, repo_key=repo_key, use_cache=use_cache) or {}


def scene_list(repo_key: str = "", limit: int = None, offset: int = 0, q: str = "",
               sort: str = "id", minimal: bool = False) -> list:
    """列出仓库场景（[{id, name, display_name, nodes, ...}]）。"""
    from src.domains.mgmt.pipeline_config import get_scenes as _impl

    return _impl(repo_key=repo_key, limit=limit, offset=offset, q=q,
                 sort=sort, minimal=minimal) or []


def scene_options_for_repos(repo_keys: list, q: str = "") -> list:
    """仓库关联场景的全量去重选项（issue 列表场景筛选取值域）。

    跨域单点：调用方传入仓库键候选集（可含跨平台别名副本），按 scene_id 去重，
    q 过滤展示名/名称/描述，不分页。返回 [{id, name, scene_name}]。
    """
    from src.domains.mgmt.pipeline_config import get_scene_options_for_repos as _impl

    return _impl(repo_keys, q=q) or []


def scene_by_id(scene_id: str, repo_key: str = "") -> dict:
    """按 scene_id 取单个仓库场景（缺省回退官方模板）。"""
    from src.domains.mgmt.pipeline_config import _query_scene_by_id as _impl

    return _impl(scene_id, repo_key=repo_key) or {}


def pipeline_transition(scene_id: str, agent_role: str, repo_key: str = "") -> dict:
    """按角色解析节点推进信息（跨域契约口：runtime 聚合/推进节点解析）。"""
    from src.domains.mgmt.pipeline_config import get_pipeline_transition as _impl

    return _impl(scene_id, agent_role, repo_key=repo_key) or {}


def node_role(node: dict) -> str:
    """节点对外角色名（tag 优先、id 兜底；跨域契约口）。"""
    from src.domains.mgmt.pipeline_config import node_role as _impl

    return _impl(node) or ""


# 原名别名：调用点只换模块路径。
get_pipeline_config = pipeline_config
get_scenes = scene_list
_query_scene_by_id = scene_by_id
get_pipeline_transition = pipeline_transition


def node_waits_for_dispatch(node: dict, next_node: dict) -> bool:
    """节点是否等待组织下派批次终态的契约口（实现见 mgmt.pipeline_config）。"""
    from src.domains.mgmt.pipeline_config import (
        node_waits_for_dispatch as _impl,
    )
    return _impl(node or {}, next_node or {})


# ---- 出网口原语：mgmt.user.repo_manager 的 GitCode REST 通道（vcs provider 用） ----
# runtime 的 vcs providers 原先函数内 `from src.domains.mgmt.user import repo_manager
# as _rm` 直接摸内部 `_req` / `_requests` / `UpstreamAPIError`。这里收敛成 public 具名
# 入口：转发体在函数内取模块对象再按属性调用，故测试对
# `src.domains.mgmt.user.repo_manager._req` / `._requests` 的 monkeypatch 契约不变
# （from-import 旧符号会让 patch 失效并真出网——实测教训）。


def gitcode_req(method: str, url: str, token: str = "", body: dict | None = None):
    """GitCode REST 请求（JSON body；>=400 抛 UpstreamAPIError）。"""
    from src.domains.mgmt.user.repo_manager import _req as _impl

    return _impl(method, url, token, body)


def gitcode_req_form(method: str, url: str, token: str, data):
    """GitCode REST 请求（x-www-form-urlencoded body；Spring form 形态端点专用）。

    只负责编码与 >=400 抛错，**端点是否需要 form 由调用方判定**。
    """
    from src.domains.mgmt.user import repo_manager as _impl

    headers = {"Content-Type": "application/x-www-form-urlencoded",
               "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = _impl._requests.request(method, url, data=data, headers=headers, timeout=30)
    if resp.status_code >= 400:
        # Issue #7347：与 JSON 通道**同一个**回落入口（架构守护 A8）——判据、留痕、审计、
        # 指标、异常重建都在 retry_pat_scope_403 里，这里只传本通道的发送回调。
        _retried = _impl.retry_pat_scope_403(
            method, url, token, resp,
            lambda _t: gitcode_req_form(method, url, _t, data))
        if _retried is not None:
            return _retried
        raise _impl.UpstreamAPIError(method, url, resp.status_code, resp.text,
                                    headers=getattr(resp, "headers", None))
    return resp.json() if resp.text.strip() else {}

# ── 共享依赖层原语：token 刷新 / 凭据探测 / 组织上下文（2026-11-18）─────────
# src/api/deps.py 与 src/api/org_context.py 是 api 组装层的共享依赖，此前直接
# `from src.domains.mgmt.user import db as user_db` / `...user.org_db import (...)`。
# api 层 import 各域 router 属组装职责，但依赖注入层拿内部 db 模块不是 —— 改走 public。


def any_repo_credential_for_repos(repo_keys) -> bool:
    """给定仓库集合里是否存在任一可用凭据。"""
    from src.domains.mgmt.user.db import any_repo_credential_for_repos as _impl

    return _impl(repo_keys)


def refresh_oauth_token(*args, **kwargs):
    """刷新 OAuth token（转发，签名以内部实现为准）。"""
    from src.domains.mgmt.user.db import refresh_oauth_token as _impl

    return _impl(*args, **kwargs)


def refresh_gitcode_oauth_token(*args, **kwargs):
    """刷新 GitCode OAuth token（转发，签名以内部实现为准）。"""
    from src.domains.mgmt.user.db import refresh_gitcode_oauth_token as _impl

    return _impl(*args, **kwargs)


def org_by_id(*args, **kwargs):
    """按 org_id 取组织行（不存在返回 None）。"""
    from src.domains.mgmt.user.org_db import get_org as _impl

    return _impl(*args, **kwargs)


def org_by_slug(*args, **kwargs):
    from src.domains.mgmt.user.org_db import get_org_by_slug as _impl

    return _impl(*args, **kwargs)


def member_role(*args, **kwargs):
    from src.domains.mgmt.user.org_db import get_member_role as _impl

    return _impl(*args, **kwargs)


def personal_org_id(*args, **kwargs):
    from src.domains.mgmt.user.org_db import get_personal_org_id as _impl

    return _impl(*args, **kwargs)


def org_member(*args, **kwargs):
    from src.domains.mgmt.user.org_db import is_org_member as _impl

    return _impl(*args, **kwargs)


# ── 组织下派快照读取口（A10 整改：runtime 引擎不得直连 mgmt 内部模块）──────
def load_org_snapshot_files(snapshot_id: str) -> tuple[dict[str, str], dict[str, dict]]:
    """读取组织下派上下文快照正文，返回 ``(files, missing)``。

    ``missing`` 覆盖 manifest 中已声明但正文不可读的条目（含原因），
    调用方须让其对上层可见，不得只取 ``files`` 静默丢弃。
    """
    from src.domains.mgmt.org_context_snapshot import load_snapshot_files as _impl

    return _impl(snapshot_id)


def get_org_dispatch_snapshot(dispatch_id: str) -> dict[str, Any]:
    """组织下派批次只读快照（dispatch + targets）。"""
    from src.domains.mgmt.org_dispatch import get_dispatch_snapshot as _impl

    return _impl(dispatch_id)


def org_dispatch_terminal_statuses() -> tuple[str, ...]:
    """组织下派终态集合（供 runtime 引擎判定聚合是否可收口）。"""
    from src.domains.mgmt.org_dispatch import DISPATCH_TERMINAL as _impl

    return tuple(_impl)

def create_provider(provider: str) -> Any:
    """VCS 平台适配器工厂（跨域入口）。实现归 src.domains.mgmt.vcs。"""
    from src.domains.mgmt.vcs import create_provider as _impl

    return _impl(provider)


def create_provider_from_repo_key(repo_key: str) -> Any:
    """按 repo_key 前缀取 provider（跨域入口）。"""
    from src.domains.mgmt.vcs import create_provider_from_repo_key as _impl

    return _impl(repo_key)


def create_repo_kwargs(provider: str, auto_init: bool = False,
                       default_branch: str = "") -> dict:
    """建仓可选参数（卡能力位驱动；跨域入口）。"""
    from src.domains.mgmt.vcs import create_repo_kwargs as _impl

    return _impl(provider, auto_init=auto_init, default_branch=default_branch)


def bot_token_status():
    """repo_bot_status 模块只读代理（runtime 域唯一合法入口，QA A10/F2）。"""
    from src.domains.mgmt import repo_bot_status as _impl
    return _impl


def sandbox_provider_governance_by_credential(credential_id: int) -> str:
    """该 credential 所属 Provider 的模板治理模式（legacy/review）；无行返回 legacy。

    runtime register 用它决定是否强制 device binding；admin 全局 Worker 新 Provider
    为 review，存量 Provider 为 legacy，避免旧 Worker 重装被 409 拦住。
    """
    try:
        with db_registry.cursor("mgmt") as c:
            c.execute("SELECT provider_id FROM grape_t_sandbox_provider_workers "
                      "WHERE credential_id=? LIMIT 1", (credential_id,))
            row = c.fetchone()
            pid = str(row[0]) if row else ""
            if not pid:
                c.execute("SELECT id FROM grape_t_sandbox_provider_config "
                          "WHERE runtime_credential_id=?", (credential_id,))
                row = c.fetchone()
                pid = str(row[0]) if row else ""
            if pid:
                c.execute("SELECT template_governance FROM grape_t_sandbox_provider_config WHERE id=?",
                          (pid,))
                row = c.fetchone()
                return str(row[0] or "legacy") if row else "legacy"
    except Exception as _e:  # 探测语义：mgmt 无独立 DSN（单库/测试拓扑）→ 回退进程库
        log.debug(f"sandbox provider governance: mgmt DSN probe failed, fallback: {_e}")
    # 单库/测试拓扑：mgmt public 无独立 DSN，回退进程库（仅同库时可用）
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c2 = db.cursor()
            c2.execute("SELECT provider_id FROM grape_t_sandbox_provider_workers "
                       "WHERE credential_id=? LIMIT 1", (credential_id,))
            r2 = c2.fetchone()
            pid2 = str(r2[0]) if r2 else ""
            if not pid2:
                c2.execute("SELECT id FROM grape_t_sandbox_provider_config "
                           "WHERE runtime_credential_id=?", (credential_id,))
                r2 = c2.fetchone()
                pid2 = str(r2[0]) if r2 else ""
            if not pid2:
                return "legacy"
            c2.execute("SELECT template_governance FROM grape_t_sandbox_provider_config WHERE id=?",
                       (pid2,))
            r2 = c2.fetchone()
            return str(r2[0] or "legacy") if r2 else "legacy"
    except Exception:
        return "legacy"


def update_sandbox_worker_capabilities(credential_id: int, *, worker_version: str = "",
                                       job_types=None, updated_at: str = "") -> int:
    """Record a Worker's declared capability snapshot on its provider_workers row.

    Owned by mgmt: runtime heartbeat/claim reach it only through this named
    primitive (runtime.public.persist_worker_capabilities). Returns the affected
    row count; 0 means the credential is not bound to any Provider.
    """
    import json
    from datetime import datetime, timezone

    try:
        cid = int(credential_id or 0)
    except (TypeError, ValueError):
        return 0
    if cid <= 0:
        return 0
    declared: list[str] = []
    for item in (job_types or []):
        name = str(item or "").strip().lower()
        if name and name not in declared:
            declared.append(name)
    stamp = str(updated_at or "").strip() or datetime.now(timezone.utc).isoformat()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("UPDATE grape_t_sandbox_provider_workers SET worker_version=?, "
                  "supported_job_types=?, capabilities_updated_at=? "
                  "WHERE credential_id=?",
                  (str(worker_version or "").strip()[:64], json.dumps(declared),
                   stamp[:64], cid))
        return int(c.rowcount or 0)


# ---------- Worker Probe Jobs (Phase 1: pull/claim/report) ----------
def _worker_job_contract():
    """Lazy access to the single source of truth for worker-job contract knobs."""
    from src.kernel import worker_job_contract as _c
    return _c


def _backfill_legacy_devbox_validation(provider_ids) -> None:
    """[P1-3] legacy DevBox Provider（validation_status=''）首次参与 claim 时自愈。

    新闸门把 DevBox '' 视为「未校验」而非 valid；存量 Provider 没有任何
    validate_cred job，若不补种会永久领不到业务 job（升级即停摆）。claim 入口
    把它们置 pending 并入队 validate_cred（幂等：已有 queued/running 不重复入队），
    下一轮 Worker 即可领取校验 job、通过后恢复业务派发。Cube 等其他平台不动。
    """
    ids = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not ids:
        return
    ph = ",".join("?" * len(ids))
    try:
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT id, runtime_credential_id FROM grape_t_sandbox_provider_config "
                      f"WHERE id IN ({ph}) AND COALESCE(platform,'')='devbox' "
                      "AND COALESCE(validation_status,'')=''", tuple(ids))
            rows = c.fetchall() or []
    except Exception as e:  # noqa: BLE001 - 补种失败不得阻断 claim 主流程
        log.warning(f"worker job claim: legacy devbox validation scan failed: {e}")
        return
    for pid, cid in rows:
        pid = str(pid or "")
        if not pid:
            continue
        try:
            # 与配置变更同一条重开链：pending + 指纹入队 + 旧指纹 job 作废/同指纹去重。
            info = requeue_provider_validation(pid, int(cid or 0), "legacy_backfill")
            if info.get("queued"):
                log.info(f"[worker-job] legacy devbox provider={pid} backfilled to "
                         f"pending + validate_cred queued "
                         f"(reason={info.get('reason')})")
        except Exception as e:  # noqa: BLE001 - 单个 Provider 失败不影响其它
            log.warning(f"worker job claim: legacy devbox backfill failed provider={pid}: {e}")


def claim_sandbox_probe_job(provider_ids, *, worker_name: str = "",
                            worker_version: str = "", lease_seconds=None,
                            platforms=None, max_attempts: int | None = None,
                            credential_id: int = 0, capabilities=None,
                            limit: int = 1) -> list:
    """Atomically claim up to ``limit`` queued worker jobs for the given providers.

    Worker-pull 契约（文档 §10.22 / §10.23；常量唯一来源
    ``src.kernel.worker_job_contract``）：
    - ``limit`` clamp 1..100（默认 1）；``lease_seconds`` 是本次租约覆盖
      （clamp 30..3600，默认 5 × 心跳 = 600s）。
    - 只投递「能力声明允许」的 job_type：老 Worker（无 capabilities）只能拿到历史
      类型（probe/health/scan/observe/cleanup）；check_template / kill_sandbox
      必须显式声明且 worker_version 非空，否则不投递（不是 claim 后判失败）。
    - 退避未到期（next_attempt_at 在未来）的 job 不投递；attempt 达到
      max_attempts（行级覆盖，默认 5）的 queued job 直接进 dead_letter，
      不再空转排队。
    - Provider 级互斥：同 Provider 已有未过期 running 时跳过（串行执行）。
    - 资格条件（Provider enabled / 平台校验 / 能力白名单 / 模板）由
      ``src.domains.mgmt.claim_eligibility`` 的 Specification 组合生成 SQL 片段与
      参数，与原内联 WHERE 等价（同一事务/锁/limit/退避/互斥语义不变）。模板
      READY 属入队期约束（设计 §10.7.4），claim 不重复筛模板行——``TemplateReadySpec``
      参与组合但输出 no-op 谓词并带 reason；retired/disabled 模板绑定 job 的清理
      与拦截由入队/巡检专项（P2）处理。

    返回 list（可能为空）；空结果的 reason 由调用方用
    ``worker_job_contract.claim_reason`` 结合 queued 类型给出。
    """
    import json as _json
    import time as _time
    from src.kernel.otel import current_trace_id, feature_span, traceparent_header
    _t0 = _time.time()
    ids = [str(x) for x in (provider_ids or []) if x]
    if not ids:
        return []
    # [P1-3] legacy DevBox '' → 置 pending + 补种 validate_cred（否则升级后
    # 这些 Provider 既非 valid 又无校验 job，业务永久停摆）。
    _backfill_legacy_devbox_validation(ids)
    _ct = _worker_job_contract()
    _allowed, _cap_reason = _ct.declared_job_types(capabilities, worker_version)
    if not _allowed:
        log.info(f"worker job claim filtered: credential={int(credential_id or 0)} "
                 f"reason={_cap_reason or 'NO_CAPABLE_JOB'}")
        return []
    ph = ",".join("?" * len(ids))
    from datetime import datetime, timedelta, timezone
    import os
    try:
        _default_max = _ct.max_attempts_value(
            max_attempts if max_attempts is not None
            else os.environ.get("PROBE_MAX_ATTEMPTS", ""))
    except Exception:
        _default_max = _ct.MAX_ATTEMPTS_DEFAULT
    _lease = _ct.worker_claim_lease_seconds(lease_seconds)
    _wanted = _ct.claim_limit(limit)
    _platforms = [str(x) for x in (platforms or []) if x]
    # 资格条件任一来源（Specification 组合）：能力白名单 ∧
    # (validate_cred 分支 ∨ 业务分支)，片段/参数由 mgmt 同域模块生成。
    from src.domains.mgmt.claim_eligibility import claim_eligibility_sql
    _elig = claim_eligibility_sql(_allowed)
    _now = datetime.now(timezone.utc).isoformat()
    jobs: list = []
    with db_registry.cursor_for("mgmt", write=True) as c:
        # Requeue jobs whose worker lease expired (crash / lost worker).
        # [P1-4] legacy running 行的 lease_until 可能是 ''（旧 Worker 包从不写租约）。
        # 只按 lease 判过期会让这些行永久 running：同 Provider 互斥永不解除，队列
        # 永久停摆。回退到 claimed_at → started_at → updated_at，且用本次租约窗口
        # 作为陈旧阈值——刚领取的旧行不会被立刻重排（避免双执行）。
        _legacy_cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=int(_lease))
        ).isoformat()
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='queued', claimed_by='', "
            "claim_credential_id=0, lease_until='', started_at='', updated_at=? "
            "WHERE provider_id IN (" + ph + ") "
            "AND status='running' AND ("
            "(lease_until<>'' AND lease_until < ?) OR "
            "(lease_until='' AND COALESCE(NULLIF(claimed_at,''), NULLIF(started_at,''), "
            "NULLIF(updated_at,''), '') < ?))",
            (_now,) + tuple(ids) + (_now, _legacy_cutoff))
        # Jobs that exhausted retries must not stay queued forever -> dead_letter.
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='dead_letter', dead_letter_at=?, "
            "error=CASE WHEN error='' THEN 'job exceeded max attempts' ELSE error END, "
            "finished_at=?, updated_at=? "
            "WHERE provider_id IN (" + ph + ") AND status='queued' "
            "AND attempt >= COALESCE(NULLIF(max_attempts,0), ?)",
            (_now, _now, _now) + tuple(ids) + (_default_max,))
    for _slot in range(_wanted):
        _claimed = False
        for _ in range(5):
            with db_registry.cursor_for("mgmt", write=True) as c:
                _plat_sql, _plat_params = "", []
                if _platforms:
                    _plat_sql = " AND p.platform IN (" + ",".join("?" * len(_platforms)) + ")"
                    _plat_params = list(_platforms)
                c.execute(
                    "SELECT j.id, j.provider_id FROM grape_t_sandbox_worker_jobs j "
                    "JOIN grape_t_sandbox_provider_config p ON p.id=j.provider_id "
                    f"WHERE j.provider_id IN ({ph}) AND j.status='queued' "
                    f"AND {_elig['fragment']} "
                    "AND (j.next_attempt_at IS NULL OR j.next_attempt_at='' "
                    "     OR j.next_attempt_at<=?) "
                    "AND j.attempt < COALESCE(NULLIF(j.max_attempts,0), ?)" + _plat_sql +
                    # 凭据绑定：claim_credential_id>0 的 job 只允许该凭据领取。
                    " AND (j.claim_credential_id=0 OR j.claim_credential_id=?)"
                    " AND NOT EXISTS (SELECT 1 FROM grape_t_sandbox_worker_jobs r "
                    "  WHERE r.provider_id=j.provider_id AND r.status='running' "
                    "  AND r.lease_until > ?)"
                    " ORDER BY j.created_at LIMIT 1",
                    tuple(ids) + tuple(_elig["params"]) + (_now, _default_max,
                                                          *_plat_params,
                                                          int(credential_id or 0), _now))
                row = c.fetchone()
                if not row:
                    break
                job_id = str(row[0])
                _prov = str(row[1] or "")
                # P1-7：先锁 Provider 行（MySQL FOR UPDATE；SQLite 用写事务串行化），
                # 再复核同 provider 是否有未过期 running；避免跨副本双重领取。
                try:
                    c.execute("SELECT id FROM grape_t_sandbox_provider_config "
                              "WHERE id=? FOR UPDATE", (_prov,))
                except Exception as _fe:
                    log.debug(f"worker job claim: FOR UPDATE unsupported, rely on write txn: {_fe}")
                c.execute("SELECT 1 FROM grape_t_sandbox_worker_jobs "
                          "WHERE provider_id=? AND status='running' AND lease_until > ? "
                          "AND id<>? LIMIT 1", (_prov, _now, job_id))
                if c.fetchone():
                    continue
                now = datetime.now(timezone.utc)
                lease = (now + timedelta(seconds=_lease)).isoformat()
                c.execute(
                    "UPDATE grape_t_sandbox_worker_jobs SET status='running', claimed_by=?, "
                    "claim_credential_id=?, claimed_at=?, lease_until=?, started_at=?, "
                    "attempt=attempt+1, worker_version=?, updated_at=? "
                    "WHERE id=? AND status='queued' "
                    "AND (claim_credential_id=0 OR claim_credential_id=?)",
                    (worker_name, int(credential_id or 0), now.isoformat(), lease,
                     now.isoformat(), worker_version or "", now.isoformat(), job_id,
                     int(credential_id or 0)))
                if int(c.rowcount or 0) != 1:
                    continue
                c.execute(
                    "SELECT id, provider_id, template_db_id, template_ref, status, "
                    "claimed_by, lease_until, attempt, job_type, claim_credential_id, "
                    "payload_json FROM grape_t_sandbox_worker_jobs WHERE id=?",
                    (job_id,))
                j = c.fetchone()
                if not j:
                    continue
                try:
                    _raw_payload = j[10] or ""
                    _payload = _json.loads(_raw_payload or "{}")
                except Exception:
                    _payload = {}
                if not isinstance(_payload, dict):
                    _payload = {}
                _trace_id = str(_payload.get("_trace_id") or "")
                _parent_tp = str(_payload.get("_traceparent") or "")
                # A13：claim 是 enqueue 的子 span（父上下文来自 payload 的 W3C
                # traceparent）；同事务把 claim span 的 traceparent 回写 payload，
                # 让 Worker 执行与 report 继续挂同一条 trace。
                with feature_span("worker_job.claim", {
                        "feature": "worker_job", "operation": "claim",
                        "provider_id": str(j[1] or ""), "job_type": j[8] or "probe",
                        "job_id": str(j[0]), "trace_id": _trace_id},
                        traceparent=_parent_tp) as _span:
                    _span_trace_id = current_trace_id(_span)
                    if _span_trace_id:
                        _trace_id = _span_trace_id
                    _claim_tp = traceparent_header(_span)
                    if _claim_tp:
                        _payload["_traceparent"] = _claim_tp
                        try:
                            c.execute(
                                "UPDATE grape_t_sandbox_worker_jobs SET payload_json=?, "
                                "updated_at=? WHERE id=?",
                                (_json.dumps(_payload, ensure_ascii=False),
                                 now.isoformat(), str(j[0])))
                        except Exception as _te:  # noqa: BLE001 — 埋点失败不改 claim 结果
                            log.debug(f"worker job claim traceparent write skipped: {_te}")
                    try:
                        if _span is not None and _span.is_recording():
                            _span.set_attribute("trace_id", _trace_id)
                    except Exception as _e:  # noqa: BLE001
                        logging.getLogger(__name__).debug("span trace_id attribute failed: %s", _e)
                    _bump_worker_job_metric(str(j[8] or "probe"), "claimed")
                    _probe_job_event(c, str(j[0]), str(j[1]), "claimed", worker_name,
                                     {"attempt": int(j[7] or 0), "lease_until": j[6],
                                      "worker_version": worker_version or "",
                                      "trace_id": _trace_id})
                    log.info(f"[worker-job] claimed job={j[0]} type={j[8] or 'probe'} "
                             f"provider={j[1]} worker={worker_name or '-'} "
                             f"trace_id={_trace_id or '-'}")
                    jobs.append({"job_id": j[0], "provider_id": j[1], "template_db_id": j[2],
                                 "template_ref": j[3] or "", "status": j[4],
                                 "payload": _payload,
                                 "claimed_by": j[5] or "", "lease_until": j[6] or "",
                                 "attempt": int(j[7] or 0), "job_type": j[8] or "probe",
                                 "claim_credential_id": int(j[9] or 0)})
                _claimed = True
                break
        if not _claimed:
            break
    _record_worker_job_claim(_time.time() - _t0)
    if jobs:
        refresh_worker_job_queue_gauge()
    return jobs

def _apply_credential_validation(provider_id: str, ok: bool, *,
                                 error: str = "", actor: str = "",
                                 fingerprint: str = "") -> dict:
    """把 Worker 的 validate_cred 结论落到 Provider（mgmt 单一写者）。"""
    from src.domains.mgmt.provider_validation import apply_result
    return apply_result(str(provider_id), ok=ok, error=error,
                        source="worker", actor=actor, fingerprint=fingerprint)


def _mark_kill_sandbox_ledger(sandbox_id: str, state: str, provider_id: str,
                              reason: str, now: str) -> int:
    """kill_sandbox 结论 → runtime 沙箱台账（经跨域契约端口，mgmt 不直写 runtime 表）。

    幂等：runtime 侧只推进 creating/running/kill_failed 的行，已 killed/lost 的终态
    行不再改写（重复/迟到回报不覆盖既有结论）。写失败向上抛出——调用方据此把 job
    转失败通道重试，而不是「job 成功、台账没动」。
    """
    sid = str(sandbox_id or "").strip()
    if not sid:
        return 0
    from src.domains.contracts.sandbox_origin import get_sandbox_origin_port
    return int(get_sandbox_origin_port().mark_sandbox_terminal(
        sid, str(state), now, str(reason)[:500], str(provider_id or ""),
        terminal_reason=str(reason)) or 0)


def _advance_worker_job_business(c, provider_id, job_type, worker_name, res, *,
                                 payload, now, job_fingerprint, trace_id, job_id):
    """非 probe job 的业务推进，必须早于 job 终态写入。

    [P1-5] 原实现先写 ``succeeded`` 再做 scan/validate 业务推进：业务动作抛错时
    job 已终态，重试入口消失，台账/Provider 状态永久不一致。现在业务推进失败会
    向上抛出，report 把 job 转失败通道（可重试），绝不落 succeeded。
    """
    _res = dict(res or {})
    if job_type == "validate_cred":
        # 状态机唯一推进口：ok → valid；invalid → invalid。幂等/指纹比对在 apply_result。
        _vres = _apply_credential_validation(
            str(provider_id),
            str(_res.get("status") or "").strip().lower() == "ok",
            error=str(_res.get("error") or ""),
            actor=worker_name, fingerprint=job_fingerprint)
        return {**_res, "validation": _vres}
    if job_type == "scan":
        # [P1-3] truncated 快照只能「补/更新看到的」，不得据此判定未出现的模板消失
        # （否则 >N 模板的 Provider 每次 scan 都误禁用后半段）。
        _truncated = bool(_res.get("templates_truncated") or _res.get("truncated"))
        _scan_kw = {"actor": worker_name or "worker-scan"}
        if _truncated:
            # 兼容既有调用形状：只有真的截断才追加新 kwarg（完整快照不改变
            # reconcile 的既有签名契约）。
            _scan_kw["truncated"] = True
        _counts = reconcile_sandbox_scan_result(
            str(provider_id), _res.get("templates") or [], **_scan_kw) or {}
        # 计数回写 job 行（与 admin 端 _record_scan_counts 同口径）。
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET scan_total=?, scan_done=?, "
            "scan_failed=?, scan_added=?, scan_disabled=?, scan_updated=?, "
            "updated_at=? WHERE id=?",
            (int(_counts.get("scanned") or 0),
             int(_counts.get("valid") or 0), 0,
             int(_counts.get("added") or 0),
             int(_counts.get("disabled") or 0),
             int(_counts.get("updated") or 0), now, job_id))
        return {**_res, "scan": _counts, "templates_truncated": _truncated}
    if job_type == "cleanup":
        _killed = list(_res.get("killed") or [])
        _rejected = []
        if _killed:
            from src.domains.contracts.sandbox_origin import get_sandbox_origin_port
            _port = get_sandbox_origin_port()
            for _sid in _killed:
                # P1-2：只允许终止本 job/provider 的行；0 行 = 他人/不存在/已终态。
                _n = _port.mark_sandbox_terminal(
                    str(_sid), "killed", now,
                    "probe cleanup killed stale probe",
                    provider_id=str(provider_id),
                    terminal_reason="probe_cleanup")
                if int(_n or 0) <= 0:
                    _rejected.append(str(_sid))
        if _rejected:
            return {**_res, "killed_rejected": _rejected}
        return _res
    if job_type == "kill_sandbox":
        # [P1-1] kill_sandbox 结果必须回写台账（原先只有同步 admin 路由写，
        # 超时/异步/Worker 重试路径全丢）。succeeded 分支：killed → 台账 killed；
        # kill_failed（平台未确认销毁）→ kill_failed，交给孤儿清扫重试。
        _sid = str(_res.get("sandbox_id")
                   or (payload or {}).get("sandbox_id") or "")
        _kst = str(_res.get("status") or "").strip().lower()
        _res["sandbox_id"] = _sid
        if _kst == "killed":
            _n = _mark_kill_sandbox_ledger(
                _sid, "killed", str(provider_id), "worker_kill_succeeded", now)
            _res["ledger_state"] = "killed" if int(_n or 0) > 0 else ""
            from src.domains.contracts.sandbox_provider_contract import (
                cloud_sandbox_kill_target,
                converge_admin_sandbox_kill,
            )
            _tgt = cloud_sandbox_kill_target(_sid) or {}
            _tpid = str(_tgt.get("provider_id") or "")
            if _tgt and (not _tpid or _tpid == str(provider_id or "")):
                _conv = converge_admin_sandbox_kill(
                    _sid, actor=str(worker_name or ""), reason="admin_killed") or {}
                if str(_conv.get("task_state") or ""):
                    _res["task_state"] = str(_conv.get("task_state") or "")
                if _conv.get("task_converged"):
                    _res["task_converged"] = True
            _res["sandbox_state"] = _res["ledger_state"]
        elif _kst in ("kill_failed", "failed"):
            _n = _mark_kill_sandbox_ledger(
                _sid, "kill_failed", str(provider_id), "worker_kill_failed", now)
            _res["ledger_state"] = "kill_failed" if int(_n or 0) > 0 else ""
        return _res
    return _res


def report_sandbox_probe_job(job_id: str, *, worker_name: str, status: str,
                             engines=None, error: str = "", result: dict | None = None,
                             credential_id: int = 0) -> dict:
    """Write a claimed worker job result (retry / backoff / dead-letter aware).

    可靠性口径（文档 §10.23）：
    - 幂等：job 已是终态 → ``idempotent``；非 running → ``ignored``（重复回报不重复计数）；
    - 失败回报：attempt 在 claim 时已 +1；未超 max_attempts（行级覆盖，默认 5）→
      ``queued`` + ``next_attempt_at``（5/15/60/300s 退避，封顶 600s）；超限 →
      ``dead_letter`` + ``dead_letter_at``（等待人工 redrive）；
    - 不可重试失败（probe 台账缺失 / WORKER_UPGRADE_REQUIRED）→ 直接 ``failed``：
      旧 Worker 包重试也不会补出台账，需要升级后重新入队；
    - probe 成功必须有 ``probe:<job_id>`` 台账行（bind_probe_sandbox rowcount>0），
      mgmt 直连执行路径已删除，这条是唯一成功判据。

    A13：整段 report 包在 ``worker_job.report`` span 里。父上下文优先取 Worker
    回报里带的 ``result._traceparent``（Worker 执行 span），否则取 job payload 里
    claim 回写的 traceparent；都没有则新起 root（OTel 未配置时全是 no-op）。
    """
    from src.kernel.otel import current_trace_id, feature_span, otel_enabled
    _payload_tid = _payload_tp = ""
    if otel_enabled():
        # 未配置 OTel 时不读 payload：no-op 路径连一次额外 SELECT 都不产生。
        _payload_tid, _payload_tp = _worker_job_trace_context(job_id)
    _result_tp = ""
    if isinstance(result, dict):
        _result_tp = str(result.get("_traceparent") or "")
    with feature_span("worker_job.report", {
            "feature": "worker_job", "operation": "report",
            "job_id": str(job_id or ""), "trace_id": _payload_tid},
            traceparent=(_result_tp or _payload_tp)) as _span:
        try:
            if _span is not None and _span.is_recording():
                _span.set_attribute("trace_id",
                                    current_trace_id(_span) or _payload_tid)
        except Exception as _e:  # noqa: BLE001 — 埋点失败不改 report 结果
            logging.getLogger(__name__).debug("span trace_id attribute failed: %s", _e)
        _out = _report_sandbox_probe_job_impl(
            job_id, worker_name=worker_name, status=status, engines=engines,
            error=error, result=result, credential_id=credential_id, _span=_span)
        try:
            if _span is not None and _span.is_recording() and isinstance(_out, dict):
                _span.set_attribute("status", str(_out.get("status") or ""))
                if _out.get("idempotent"):
                    _span.set_attribute("idempotent", True)
                if _out.get("ignored"):
                    _span.set_attribute("ignored", True)
        except Exception as _e:  # noqa: BLE001
            logging.getLogger(__name__).debug("span finalize failed: %s", _e)
        try:
            if (isinstance(_out, dict) and _out.get("provider_id")
                    and str(_out.get("job_type") or "") in ("probe", "scan")
                    and str(_out.get("status") or "") in ("succeeded", "failed", "dead_letter")):
                schedule_sandbox_template_probe_jobs(str(_out.get("provider_id") or ""))
        except Exception as _sch:  # noqa: BLE001 - 自动排程失败不影响本次回报结果
            logging.getLogger(__name__).warning(
                f"probe job post-report schedule failed: {_sch}")
        return _out


def _report_sandbox_probe_job_impl(job_id: str, *, worker_name: str, status: str,
                                   engines=None, error: str = "", result: dict | None = None,
                                   credential_id: int = 0, _span=None) -> dict:
    """report 的业务实现（span 由公开入口 ``report_sandbox_probe_job`` 包裹）。"""
    import json
    from datetime import datetime, timezone
    wanted = str(status or "").strip().lower()
    if wanted not in ("succeeded", "failed"):
        raise ValueError("status must be succeeded or failed")
    _ct = _worker_job_contract()
    # A：白名单口径不变——只保留 runtime 注册表内的引擎名并去重。
    from src.domains.contracts.sandbox_jobs_contract import engine_types
    _engine_types = set(engine_types())
    names = []
    for e in (engines or []):
        name = e.get("engine") if isinstance(e, dict) else e
        name = (name or "").strip()
        if name and name in _engine_types and name not in names:
            names.append(name)
    now = datetime.now(timezone.utc).isoformat()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT provider_id, template_db_id, template_ref, claimed_by, status, job_type, "
                  "worker_version, claim_credential_id, payload_json, attempt, max_attempts, "
                  "next_attempt_at "
                  "FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        row = c.fetchone()
        if not row:
            return {}
        provider_id, template_db_id, template_ref = row[0], row[1], str(row[2] or "")
        claimed_by, current, job_type = row[3] or "", row[4] or "", str(row[5] or "probe")
        # A13：provider_id/job_type 只有本函数解析出来；补到 report span 上。
        try:
            if _span is not None and _span.is_recording():
                _span.set_attribute("provider_id", str(provider_id or ""))
                _span.set_attribute("job_type", job_type)
        except Exception as _e:  # noqa: BLE001 — 埋点失败不改 report 结果
            logging.getLogger(__name__).debug("span provider attribute failed: %s", _e)
        _worker_version = str(row[6] or "")
        _claim_cid = int(row[7] or 0)
        _attempt = int(row[9] or 0) if len(row) > 9 else 0
        _max_attempts = row[10] if len(row) > 10 else None
        # A13：report 侧从 payload_json 取回 claim 时的 trace_id（无新列）。
        _trace_id = ""
        _job_fp = ""
        _pj: dict = {}
        try:
            _raw_payload = row[8] if len(row) > 8 else ""
            _parsed = json.loads(_raw_payload or "{}")
            if isinstance(_parsed, dict):
                _pj = _parsed
                _trace_id = str(_pj.get("_trace_id") or "")
                # [P0] claim 时写进 payload 的配置指纹：回报时比对，配置已变 → 结论丢弃。
                _job_fp = str(_pj.get("config_fingerprint") or "")
        except Exception:
            _trace_id = ""
            _job_fp = ""
            _pj = {}
        # [P2-1] 新 job 以 claim_credential_id 为准；旧 job 回退 claimed_by 精确匹配。
        if _claim_cid > 0:
            if int(credential_id or 0) != _claim_cid:
                raise PermissionError("probe job is claimed by another credential")
        elif claimed_by and worker_name and claimed_by != worker_name:
            raise PermissionError("probe job is claimed by another worker")
        if current in ("succeeded", "failed", "cancelled", "dead_letter"):
            # 重复回报：返回既有终态，不重复计数、不重复退避。
            return {"job_id": job_id, "status": current, "idempotent": True,
                    "attempts": _attempt}
        if current != "running":
            return {"job_id": job_id, "status": current, "ignored": True,
                    "attempts": _attempt}

        _res = result if isinstance(result, dict) else {}
        _ledger_missing = bool(_res.get("ledger_missing"))
        _non_retryable = _ledger_missing
        # 非 probe job：成功即终态；失败按可靠性口径进入重试或 DLQ。
        if job_type != "probe":
            if wanted == "succeeded":
                # 校验结论只有 ok/invalid 两种；未知结论不得写成 succeeded 后
                # 又静默不推进状态（会让 pending 永远 pending）。
                if job_type == "validate_cred":
                    _vr = str(_res.get("status") or "").strip().lower()
                    if _vr not in ("ok", "invalid"):
                        wanted = "failed"
                        _non_retryable = True
                        error = (f"validate_cred result status must be ok/invalid, "
                                 f"got {_vr or '(empty)'}")[:512]
            if wanted == "succeeded":
                # [P1-5] 业务推进先于终态（同一 report 事务边界）：失败则不落
                # succeeded，交给失败通道重试；否则 job 已终态而业务动作没发生。
                try:
                    _res = _advance_worker_job_business(
                        c, provider_id, job_type, worker_name, _res,
                        payload=_pj, now=now, job_fingerprint=_job_fp,
                        trace_id=_trace_id, job_id=job_id)
                except Exception as _be:  # noqa: BLE001 - 业务失败 → job 可重试
                    log.warning(f"[worker-job] business advance failed job={job_id} "
                                f"type={job_type}: {_be}")
                    error = (f"business advance failed: {_be}")[:512]
                    wanted = "failed"
                    _non_retryable = False
            if wanted == "succeeded":
                _row_res = {**_res, "_trace_id": _trace_id} if _trace_id else _res
                c.execute(
                    "UPDATE grape_t_sandbox_worker_jobs SET status='succeeded', result_json=?, "
                    "error='', finished_at=?, updated_at=? WHERE id=? AND status='running'",
                    (json.dumps(_row_res, ensure_ascii=False), now, now, job_id))
                c.execute("SELECT status FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
                _st_row = c.fetchone()
                if not _st_row or str(_st_row[0] or "") != "succeeded":
                    return {"job_id": job_id, "status": current, "ignored": True}
                _record_worker_job_duration(job_id, job_type, "succeeded")
                _bump_worker_job_metric(job_type, "succeeded")
                log.info(f"[worker-job] reported job={job_id} type={job_type} "
                         f"status=succeeded worker={worker_name or '-'} "
                         f"trace_id={_trace_id or '-'}")
                _probe_job_event(c, job_id, provider_id, "reported", worker_name,
                                 {"job_type": job_type, "status": "succeeded",
                                  "result": _res, "trace_id": _trace_id})
                if job_type == "validate_cred":
                    # 状态机唯一推进口：ok → valid/enabled；invalid → invalid/disabled
                    # + 尽力回收 relay Key（幂等，见 provider_validation.apply_result）。
                    _vres = _apply_credential_validation(
                        str(provider_id),
                        str(_res.get("status") or "").strip().lower() == "ok",
                        error=str(_res.get("error") or ""),
                        actor=worker_name, fingerprint=_job_fp)
                    _res = {**(_res or {}), "validation": _vres}
                if job_type == "check_template":
                    # check_template 结果回写模板台账：软入队时这些模板被写成
                    # last_check_status='queued'，ready 判定只认 ok/ready——不回写就
                    # 永远进不了建箱。按 job 行上的 template_db_id/template_ref 定位。
                    try:
                        _ct_res = _res if isinstance(_res, dict) else {}
                        _ct_ok = str(_ct_res.get("status") or "").strip().lower() in ("ok", "ready", "valid")
                        _ct_err = "" if _ct_ok else str(_ct_res.get("error") or "template check failed")[:500]
                        c.execute(
                            "SELECT template_db_id, template_ref FROM grape_t_sandbox_worker_jobs "
                            "WHERE id=?", (job_id,))
                        _ct_row = c.fetchone() or ("", "")
                        _ct_db, _ct_ref = str(_ct_row[0] or ""), str(_ct_row[1] or "")
                        _ct_where = "provider_id=? AND (id=? OR template_id=?)" if _ct_db                             else "provider_id=? AND template_id=?"
                        _ct_args = ((str(provider_id), _ct_db, _ct_ref) if _ct_db
                                    else (str(provider_id), _ct_ref))
                        c.execute(
                            "UPDATE grape_t_sandbox_templates SET last_check_status=?, "
                            "last_check_error=?, last_check_at=?, updated_at=? WHERE " + _ct_where,
                            ("ok" if _ct_ok else "failed", _ct_err, now, now) + _ct_args)
                    except Exception as _ce:  # noqa: BLE001 - 回写失败不回滚 job 终态
                        log.warning(f"[worker-job] check_template writeback failed job={job_id}: {_ce}")
                # scan 的 reconcile + 计数回写只有一处：上面 _advance_worker_job_business
                # 的 scan 分支（P1-5 业务推进先于终态）。这里原先又跑了一遍，第二次
                # reconcile 面对「模板已落库」的快照会把 added 重算成 0 并覆盖第一次的
                # 正确计数；幂等标记用 scan_done>0 也判不出来（0 是合法计数）。
                # 回归见 tests/mgmt/test_scan_lease_timeout.py::test_report_scan_success_calls_reconcile。
                if job_type == "cleanup":
                    _killed = list((_res or {}).get("killed") or [])
                    _rejected = []
                    if _killed:
                        try:
                            from src.domains.contracts.sandbox_origin import get_sandbox_origin_port
                            _port = get_sandbox_origin_port()
                            for _sid in _killed:
                                try:
                                    _n = _port.mark_sandbox_terminal(
                                        str(_sid), "killed", now,
                                        "probe cleanup killed stale probe",
                                        provider_id=str(provider_id))
                                except Exception as _one:
                                    log.warning(f"cleanup ledger mark failed sid={_sid}: {_one}")
                                    _n = 0
                                # P1-2：只允许终止本 job/provider 的行；0 行 = 他人/不存在，
                                # 不得静默当作已清理。
                                if int(_n or 0) <= 0:
                                    _rejected.append(str(_sid))
                        except Exception as _le:
                            log.warning(f"cleanup ledger mark failed: {_le}")
                    if _rejected:
                        _res = {**(_res or {}), "killed_rejected": _rejected}
                    return {"job_id": job_id, "provider_id": provider_id,
                            "job_type": job_type, "status": "succeeded", "result": _res}
                return {"job_id": job_id, "provider_id": provider_id,
                        "job_type": job_type, "status": "succeeded", "result": _res}
            # wanted == failed：退避重试 or 进 DLQ。
            if job_type == "kill_sandbox":
                # [P1-1] 失败分支同样回写台账：平台箱状态未确认，落 kill_failed
                # 交孤儿清扫重试；已 killed 的终态行不会被覆盖。
                _ksid = str(_res.get("sandbox_id")
                            or (_pj or {}).get("sandbox_id") or "")
                try:
                    _mark_kill_sandbox_ledger(
                        _ksid, "kill_failed", str(provider_id),
                        f"kill_sandbox job failed: {error}", now)
                except Exception as _ke:  # noqa: BLE001 - 台账不可写不阻断 job 终态
                    log.warning(f"[worker-job] kill_sandbox ledger writeback on failure "
                                f"missed job={job_id}: {_ke}")
            return _finish_worker_job_failure(
                c, job_id, provider_id, job_type, worker_name, error, _res,
                _attempt, _max_attempts, now, _trace_id,
                retryable=not _non_retryable, worker_version=_worker_version,
                template_db_id=template_db_id, job_fingerprint=_job_fp)
        # ---- probe job ----
        probe_status = "ok" if wanted == "succeeded" else "failed"
        if wanted == "succeeded":
            # 服务端核验：probe 成功的必要证据是 runtime 台账里存在 probe:<job_id> 行。
            # bind 契约的 UPDATE 必写 observed_at，故 rowcount>0 可作存在性证明；
            # 0 行 = 数据面从未把创建状态落账 → job 不得 succeeded（UI 不显示成功）。
            _bound = 0
            try:
                from src.domains.contracts.sandbox_origin import get_sandbox_origin_port
                _bound = int(get_sandbox_origin_port().bind_probe_sandbox(
                    job_id, str(provider_id), template_ref, names, now) or 0)
            except Exception as _be:
                log.warning(f"probe ledger bind failed for {job_id}: {_be}")
            if _bound <= 0:
                _ledger_missing = True
                wanted = "failed"
                probe_status = "failed"
                error = (f"probe ledger missing: no sandbox-status recorded for probe job "
                         f"{job_id}" + (f" ({error})" if error else ""))
                # [9991 旧包门禁 2026-12-18] claim 后没有台账 = 该 Worker 包还是旧的
                # （不认识 probe ledger 契约）。能拿到 worker_version 才判升级；拿不到
                # 只保留 ledger_missing，不臆造版本结论。
                if _worker_version:
                    error = (f"WORKER_UPGRADE_REQUIRED: worker package {_worker_version} "
                             "predates the probe ledger contract; upgrade the Worker "
                             f"package and re-probe ({error})")[:512]
        if wanted == "failed":
            # 台账缺失 = 旧包，重试无意义；其余失败按退避重试。
            return _finish_worker_job_failure(
                c, job_id, provider_id, job_type, worker_name, error, _res,
                _attempt, _max_attempts, now, _trace_id,
                retryable=not _ledger_missing, worker_version=_worker_version,
                template_db_id=template_db_id, job_fingerprint=_job_fp,
                probe_result={"engines": names, "probe_status": "failed",
                              "ledger_missing": _ledger_missing,
                              "error_code": ("WORKER_UPGRADE_REQUIRED"
                                             if (_ledger_missing and _worker_version) else ""),
                              "worker_version": (_worker_version
                                                 if (_ledger_missing and _worker_version) else ""),
                              "_trace_id": _trace_id})
        # Probe succeeded even with zero engines: the probe result is ok;
        # the template remains governed by its existing review/enable state.
        probe_result = {"engines": names, "probe_status": "ok",
                        "_trace_id": _trace_id}
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='succeeded', result_json=?, error='', "
            "finished_at=?, updated_at=? WHERE id=? AND status='running'",
            (json.dumps(probe_result, ensure_ascii=False), now, now, job_id))
        c.execute("SELECT status FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        _st_row = c.fetchone()
        if not _st_row or str(_st_row[0] or "") != "succeeded":
            return {"job_id": job_id, "status": current, "ignored": True}
        _record_worker_job_duration(job_id, job_type, "succeeded")
        _bump_worker_job_metric(job_type, "succeeded")
        log.info(f"[worker-job] reported job={job_id} type=probe "
                 f"status=succeeded worker={worker_name or '-'} "
                 f"trace_id={_trace_id or '-'}")
        _probe_job_event(c, job_id, provider_id, "reported", worker_name,
                         {"status": "succeeded", "probe_status": probe_status,
                          "engines": names, "trace_id": _trace_id})
        c.execute(
            "UPDATE grape_t_sandbox_templates SET engines=?, probe_status=?, "
            "probe_error='', last_probe_at=?, updated_at=?, updated_by=? WHERE id=?",
            (json.dumps(names, ensure_ascii=False), probe_status, now, now,
             f"worker:{worker_name or '-'}", template_db_id))
        _bound_names = []
        if names:
            c.execute("SELECT enabled FROM grape_t_sandbox_templates WHERE id=? AND provider_id=?",
                      (template_db_id, provider_id))
            _tpl = c.fetchone()
            if _tpl and int(_tpl[0] or 0):
                for _et in names:
                    _ups = _upsert_sandbox_binding_with(
                        c, str(provider_id), _et, template_db_id, now)
                    if _ups in ("inserted", "updated"):
                        _bound_names.append(_et)
        return {"job_id": job_id, "provider_id": provider_id, "job_type": "probe",
                "template_db_id": template_db_id, "status": "succeeded",
                "probe_status": probe_status, "engines": names,
                "engines_bound": _bound_names}


def _finish_worker_job_failure(c, job_id, provider_id, job_type, worker_name, error,
                               res, attempt, max_attempts, now, trace_id,
                               *, retryable: bool = True, worker_version: str = "",
                               template_db_id: str = "",
                               job_fingerprint: str = "",
                               probe_result: dict | None = None) -> dict:
    """失败态落库：未超限 → queued + 退避；超限/不可重试 → failed / dead_letter。

    调用方必须已确认 job 仍为 running（状态机幂等，重复回报不会重复计数）。
    """
    import json
    from datetime import datetime, timedelta, timezone
    _ct = _worker_job_contract()
    next_status, delay = _ct.retry_decision(attempt, max_attempts, retryable=retryable)
    if probe_result is not None:
        _payload = dict(probe_result)
    else:
        _payload = {**(res or {})}
    if trace_id:
        _payload["_trace_id"] = trace_id
    _payload["attempt"] = int(attempt or 0)
    _err = (error or "")[:512]
    if next_status == "queued":
        _next = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='queued', claimed_by='', "
            "claim_credential_id=0, lease_until='', started_at='', "
            "finished_at='', "
            "next_attempt_at=?, error=?, result_json=?, updated_at=? "
            "WHERE id=? AND status='running'",
            (_next, _err, json.dumps(_payload, ensure_ascii=False), now, job_id))
        c.execute("SELECT status FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        _st = c.fetchone()
        if not _st or str(_st[0] or "") != "queued":
            return {"job_id": job_id, "status": "running", "ignored": True}
        _bump_worker_job_metric(job_type, "retried")
        _bump_job_retry_metric(job_type)
        log.warning(f"[worker-job] retry scheduled job={job_id} type={job_type} "
                    f"attempt={attempt} delay={delay}s trace_id={trace_id or '-'}")
        _probe_job_event(c, job_id, provider_id, "retry_scheduled", worker_name,
                         {"job_type": job_type, "attempt": int(attempt or 0),
                          "delay_seconds": delay, "next_attempt_at": _next,
                          "error": _err[:200], "trace_id": trace_id})
        return {"job_id": job_id, "provider_id": provider_id, "job_type": job_type,
                "status": "queued", "retryable": True, "attempts": int(attempt or 0),
                "next_attempt_at": _next, "error": _err}
    # 终态：dead_letter（可重试但超限）或 failed（不可重试）。
    final = "dead_letter" if retryable else "failed"
    if final == "dead_letter":
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='dead_letter', dead_letter_at=?, "
            "finished_at=?, error=?, result_json=?, updated_at=? "
            "WHERE id=? AND status='running'",
            (now, now, _err, json.dumps(_payload, ensure_ascii=False), now, job_id))
        _bump_job_dead_letter_metric(job_type)
    else:
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='failed', finished_at=?, error=?, "
            "result_json=?, updated_at=? WHERE id=? AND status='running'",
            (now, _err, json.dumps(_payload, ensure_ascii=False), now, job_id))
    c.execute("SELECT status FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
    _st = c.fetchone()
    if not _st or str(_st[0] or "") != final:
        return {"job_id": job_id, "status": "ignored", "ignored": True}
    _bump_worker_job_metric(job_type, final)
    _record_worker_job_duration(job_id, job_type, final)
    log.warning(f"[worker-job] {final} job={job_id} type={job_type} "
                f"attempt={attempt} worker={worker_name or '-'} "
                f"trace_id={trace_id or '-'} error={_err[:200]}")
    _probe_job_event(c, job_id, provider_id, final, worker_name,
                     {"job_type": job_type, "attempt": int(attempt or 0),
                      "error": _err[:200], "trace_id": trace_id})
    if job_type == "probe":
        _not_found = ("not found" in _err.lower() or "404" in _err.lower())
        # Probe failures only update probe metadata; governance state
        # (review_status/enabled) stays untouched so the owner can see and retry.
        c.execute(
            "UPDATE grape_t_sandbox_templates SET probe_status='failed', probe_error=?, "
            "source_status=CASE WHEN ? THEN 'missing' ELSE source_status END, "
            "last_probe_at=?, updated_at=?, updated_by=? WHERE id=?",
            (_err or "worker probe failed", 1 if _not_found else 0,
             now, now, f"worker:{worker_name or '-'}", template_db_id))
    if job_type == "validate_cred":
        # [P0] 终态失败必须落可见错误态：否则 Provider 永远 pending/validating，
        # 页面无从发现 job 已死，也没有 redrive 线索。同一游标/事务落库。
        try:
            from src.domains.mgmt.provider_validation import note_job_terminal_failure
            note_job_terminal_failure(c, str(provider_id), error=_err, now=now,
                                      attempts=int(attempt or 0),
                                      fingerprint=job_fingerprint)
        except Exception as _ve:  # noqa: BLE001 - 标注失败不得吞掉 job 终态
            log.warning(f"[worker-job] validate_cred terminal state note failed "
                        f"provider={provider_id}: {_ve}")
    return {"job_id": job_id, "provider_id": provider_id, "job_type": job_type,
            "status": final, "retryable": False, "attempts": int(attempt or 0),
            "dead_letter_at": now if final == "dead_letter" else "", "error": _err}

def sandbox_probe_job_provider(job_id: str) -> dict:
    """Server-derived job ownership; never trust the worker-supplied provider id."""
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT provider_id, template_db_id, claimed_by, status, "
                  "claim_credential_id FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        row = c.fetchone()
        if not row:
            return {}
        return {"provider_id": row[0], "template_db_id": row[1],
                "claimed_by": row[2] or "", "status": row[3] or "",
                "claim_credential_id": int(row[4] or 0)}


def sandbox_probe_job_context(job_id: str) -> dict:
    """Server-authored probe job identity for write authorization.

    Returns provider_id/template_ref/template_name/status for the job (mgmt-owned).
    Never trusts worker-supplied provider/template. ``{}`` when the job does not
    exist — callers must fail closed.
    """
    with db_registry.cursor_for("mgmt") as c:
        c.execute(
            "SELECT j.provider_id, j.template_db_id, j.template_ref, j.status, "
            "COALESCE(t.name, ''), j.claimed_by, j.claim_credential_id "
            "FROM grape_t_sandbox_worker_jobs j "
            "LEFT JOIN grape_t_sandbox_templates t ON t.id = j.template_db_id "
            "WHERE j.id = ?", (str(job_id),))
        row = c.fetchone()
        if not row:
            return {}
    return {"provider_id": str(row[0] or ""), "template_db_id": str(row[1] or ""),
            "template_ref": str(row[2] or ""), "status": str(row[3] or ""),
            "template_name": str(row[4] or ""), "claimed_by": str(row[5] or ""),
            "claim_credential_id": int(row[6] or 0)}


def renew_sandbox_probe_job(job_id: str, *, worker_name: str,
                            lease_seconds: int = 600, credential_id: int = 0) -> dict:
    """Extend a running probe lease; only the current claimant may renew.

    [P2-1] 新 job 以 ``claim_credential_id`` 比对；旧 job（该列为 0）只允许
    ``claimed_by`` 与 worker_name 精确匹配，绝不按 provider 兜底放宽。
    """
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    lease = (now + timedelta(seconds=max(30, int(lease_seconds or 600)))).isoformat()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT claimed_by, claim_credential_id, status "
                  "FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        _ident = c.fetchone()
        if not _ident:
            return {}
        _claimed_by, _claim_cid, _status = (str(_ident[0] or ""),
                                            int(_ident[1] or 0), str(_ident[2] or ""))
        if _status != "running":
            return {}
        if _claim_cid > 0:
            if int(credential_id or 0) != _claim_cid:
                raise PermissionError("probe job is claimed by another credential")
        elif _claimed_by and worker_name and _claimed_by != str(worker_name):
            raise PermissionError("probe job is claimed by another worker")
        c.execute("UPDATE grape_t_sandbox_worker_jobs SET lease_until=?, updated_at=? "
                  "WHERE id=? AND status='running' AND claimed_by=?",
                  (lease, now.isoformat(), job_id, worker_name))
        if int(c.rowcount or 0) != 1:
            return {}
        c.execute("SELECT provider_id FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        _row = c.fetchone()
        _probe_job_event(c, job_id, (_row[0] if _row else ""), "heartbeat", worker_name,
                         {"lease_until": lease})
        return {"job_id": job_id, "lease_until": lease}



def _probe_job_event(c, job_id: str, provider_id: str, action: str,
                     worker: str = "", detail: dict | None = None) -> None:
    """Best-effort audit event; never break claim/report on event write failure."""
    try:
        import json
        from datetime import datetime, timezone
        from src.kernel.sandbox_uid import new_row_uid
        c.execute(
            "INSERT INTO grape_t_sandbox_worker_job_events "
            "(id, job_id, provider_id, action, worker, detail_json, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (new_row_uid(), job_id, str(provider_id or ""), action[:32],
             str(worker or "")[:191],
             json.dumps(detail or {}, ensure_ascii=False)[:4000],
             datetime.now(timezone.utc).isoformat()))
    except Exception as e:  # noqa: BLE001 - audit is best-effort
        log.warning(f"probe job event write failed: {e}")



def acquire_probe_claim_slot(credential_id: int, min_interval_sec: float = 2.0) -> dict:
    """DB-backed cross-replica claim rate limit（纯派生，不建表）。

    口径（同 key / 同窗口 / 同 limit）：
    - key = 凭据（``claim_credential_id``），不是 Provider。
    - window = ``min_interval_sec``（调用方 ``PROBE_CLAIM_MIN_INTERVAL_SEC``，默认 2s）。
    - limit = ``PROBE_CLAIM_MAX_PER_WINDOW``（默认 1，与原限速表“一凭据一窗口
      最多一次”同语义）。

    判据完全来自 ``grape_t_sandbox_worker_jobs`` 的 claim 事实：
    窗口内 ``claim_credential_id=? AND claimed_at>cutoff`` 的行数就是已用槽位；
    每次 claim 都在同一事务里写 ``claimed_at``/``claim_credential_id``
    （见 ``claim_sandbox_probe_job`` 的 UPDATE），时间用服务端 UTC。
    不建表、不加列；走索引 ``idx_worker_jobs_claimed_at(claim_credential_id,
    claimed_at)``。COUNT 后 claim 存在极窄竞争窗口（与原表读改写同级）；
    真正的双领由 claim 的行条件更新兜底。读失败 fail-open 并留 warning。
    Returns {"allowed": bool, "retry_after": int}.
    """
    import os
    from datetime import datetime, timedelta, timezone
    try:
        interval = max(0.0, float(min_interval_sec or 0))
    except Exception:
        interval = 2.0
    try:
        limit = max(1, int(os.environ.get("PROBE_CLAIM_MAX_PER_WINDOW", "1") or "1"))
    except Exception:
        limit = 1
    if interval <= 0:
        return {"allowed": True, "retry_after": 0}
    now = datetime.now(timezone.utc)  # 服务端时间，不用客户端
    cutoff_s = (now - timedelta(seconds=interval)).isoformat()
    _cid = int(credential_id)
    try:
        with db_registry.cursor_for("mgmt", write=True) as c:
            c.execute("SELECT COUNT(*), MIN(claimed_at) "
                      "FROM grape_t_sandbox_worker_jobs "
                      "WHERE claim_credential_id=? AND claimed_at<>'' AND claimed_at>?",
                      (_cid, cutoff_s))
            row = c.fetchone() or (0, None)
            used = int(row[0] or 0)
            if used < limit:
                return {"allowed": True, "retry_after": 0}
            retry = max(1, int(interval))
            try:
                oldest = datetime.fromisoformat(str(row[1] or ""))
                retry = max(1, int(interval - (now - oldest).total_seconds()) + 1)
            except (TypeError, ValueError) as _te:
                retry = max(1, int(interval))
                log.debug(f"probe claim rate retry_after parse skipped: {_te}")
            return {"allowed": False, "retry_after": retry}
    except Exception as e:  # noqa: BLE001 - fail-open on infra read failure
        log.warning(f"probe claim rate DB check failed: {e}")
        return {"allowed": True, "retry_after": 0}


def purge_sandbox_worker_job_events(retention_days: int = 30) -> int:
    """Delete old worker job audit events; called with process-local throttling."""
    from datetime import datetime, timedelta, timezone
    try:
        days = max(1, int(retention_days or 30))
    except Exception:
        days = 30
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_job_events WHERE created_at < ?", (cutoff,))
        return int(c.rowcount or 0)


def purge_sandbox_scan_jobs(retention_days: int = 30) -> int:
    """Delete terminal scan job rows older than ``retention_days`` (A7).

    scan job 是 worker_jobs 里 ``job_type='scan'`` 的行：保留期清理只作用于终态
    （succeeded / failed）；queued / running 永不按时间删——它们先由
    ``_expire_stale_scan_jobs`` 判 failed，再进入本清理。终态集合显式钉死，
    避免未来新增中间态被静默当终态清掉。
    调用方负责进程内节流（见 ``global_workers_templates._maybe_purge_scan_jobs``）。
    """
    from datetime import datetime, timedelta, timezone
    try:
        days = max(1, int(retention_days or 30))
    except Exception:
        days = 30
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs "
                  "WHERE job_type='scan' AND status IN ('succeeded','failed') "
                  "AND created_at < ?", (cutoff,))
        return int(c.rowcount or 0)



def sandbox_probe_origin(job_id: str, provider_id: str = "") -> dict:
    """Resolve an opaque probe job id to server-side origin (type/template/engine).

    The worker only sends the opaque job id; type/template/engine are derived
    here, never trusted from the data plane.
    """
    import json
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT id, provider_id, template_ref, template_db_id, job_type, status, "
                  "result_json FROM grape_t_sandbox_worker_jobs WHERE id=?", (str(job_id),))
        row = c.fetchone()
    if not row:
        return {}
    if str(provider_id or "") not in ("", "0") and str(row[1] or "") != str(provider_id):
        return {}
    engines = []
    try:
        _res = json.loads(row[6] or "{}") if isinstance(row[6], (str, bytes)) else (row[6] or {})
        engines = list((_res or {}).get("engines") or [])
    except Exception as _pe:  # 探测语义：result_json 坏串按无引擎收口
        log.debug(f"probe origin: result_json unparsable, engines=[]: {_pe}")
    return {"origin_kind": "probe", "origin_job_id": str(row[0]),
            "template_id": str(row[2] or ""), "template_db_id": str(row[3] or ""),
            "job_type": str(row[4] or ""), "status": str(row[5] or ""),
            "engine_type": str(engines[0].get("engine") if engines and isinstance(engines[0], dict) else (engines[0] if engines else "") or "")}


def list_active_sandbox_worker_jobs(provider_id: str, job_type: str = "") -> list:
    """Active (queued/running) management jobs for a provider, for dedupe."""
    _sql = ("SELECT id, job_type FROM grape_t_sandbox_worker_jobs "
            "WHERE provider_id=? AND status IN ('queued','running')")
    _args = [provider_id]
    if job_type:
        _sql += " AND job_type=?"
        _args.append(str(job_type)[:16])
    with db_registry.cursor_for("mgmt") as c:
        c.execute(_sql, tuple(_args))
        return [(str(r[0]), str(r[1] or "")) for r in (c.fetchall() or [])]


def purge_terminal_sandbox_worker_jobs(retention_days: int = 90,
                                       dry_run: bool = True) -> dict:
    """清理过期 sandbox worker job 台账（仅 succeeded/failed/cancelled）。

    活跃 queued/running 永不删除；默认 dry-run，返回将删/已删数量。表归 mgmt
    （控制面台账），SQL 只在本域一份；runtime.public 的同名管理入口转发到这里，
    调用方与返回结构不变。
    """
    from datetime import datetime, timedelta, timezone
    _days = max(1, int(retention_days or 90))
    _cut = (datetime.now(timezone.utc) - timedelta(days=_days)).isoformat()
    _where = ("WHERE status IN ('succeeded','failed','cancelled') "
              "AND COALESCE(NULLIF(finished_at,''), updated_at) < ?")
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs " + _where, (_cut,))
        _would = int((c.fetchone() or [0])[0] or 0)
        _deleted = 0
        if not dry_run and _would:
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs " + _where, (_cut,))
            _deleted = int(c.rowcount or 0)
    return {"retention_days": _days, "cutoff": _cut, "dry_run": bool(dry_run),
            "would_delete": _would, "deleted": _deleted}


# ── A13 观测接入：Worker 拉取式管理任务 ─────────────────────────────────────
# 指标 grape_sandbox_worker_jobs_total{job_type,status}：job_type 与台账同口径
# （按 16 字符截断），status = enqueued / succeeded / failed；终态与入队分开计数，
# 二者比率即「丢单率」。
# 不变量：指标失败绝不阻断主流程——惰性注册、缺 prometheus_client 降级 None、递增异常只 debug。
# 锚点复用同一 Counter 避免 DuplicateTimeseries（不复用 obs_counter：它在 runtime 域内部）。
# 注：job 计数的收集器唯一定义在 src/kernel/sandbox_worker_metrics.py，本域不再
# 自建 Counter（早期自建版与 kernel 同名注册冲突，ValueError 被吞后所有调用点
# 静默 no-op）。`_bump_worker_job_metric` 直接委托 kernel `record_job_event`。


def _bump_worker_job_metric(job_type: str, status: str) -> None:
    """A13：worker job 计数（enqueued/claimed/succeeded/failed/...），失败只留痕。"""
    try:
        from src.kernel import sandbox_worker_metrics as _swm

        _swm.record_job_event(job_type, status)
    except Exception as _e:  # noqa: BLE001 - 指标失败绝不影响主流程
        log.debug(f"worker job metric skipped ({job_type}/{status}): "
                  f"{type(_e).__name__}: {_e}")


_JOB_QUEUE_GAUGE = "grape_sandbox_worker_jobs_queued"
_JOB_CLAIM_HIST = "grape_sandbox_worker_job_claim_seconds"
_JOB_DURATION_HIST = "grape_sandbox_worker_job_duration_seconds"
_JOB_RETRY_COUNTER = "grape_sandbox_job_retries_total"
_JOB_DLQ_COUNTER = "grape_sandbox_job_dead_letter_total"
_worker_job_extra_metrics: dict = {}
_worker_job_extra_lock = threading.Lock()


def _worker_job_extra_metric(name, kind):
    """惰性注册并缓存额外 job 指标（失败返回 None，绝不抛）。"""
    with _worker_job_extra_lock:
        if name in _worker_job_extra_metrics:
            return _worker_job_extra_metrics[name]
        obj = None
        try:
            from prometheus_client import Counter as _Counter
            from prometheus_client import Gauge as _Gauge
            from prometheus_client import Histogram as _Histogram

            from src.domains.insight import public as _ins_pub
            _registry = _ins_pub.prometheus_registry()
            _anchor = getattr(_registry, "_grape_worker_job_extra", None)
            if _anchor is None:
                _anchor = {}
                setattr(_registry, "_grape_worker_job_extra", _anchor)
            obj = _anchor.get(name)
            if obj is None:
                # a13 的 kernel 收集器可能已在同一 registry 注册同名指标；重复注册会让
                # /metrics 抛 DuplicateTimeseries（整包导不出）。注册点唯一在 kernel，
                # 这里优先复用现成收集器，而不是再建一个。
                obj = (getattr(_registry, "_names_to_collectors", None) or {}).get(name)
            if obj is None:
                if kind == "gauge":
                    obj = _Gauge(name, "Sandbox worker jobs queued by job_type (A13/§10.23).",
                                 ["job_type"], registry=_registry)
                elif kind == "histogram":
                    obj = _Histogram(name, "Sandbox worker job timing (A13/§10.23).",
                                     ["job_type", "status"], registry=_registry,
                                     buckets=(0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800))
                else:
                    obj = _Counter(name, "Sandbox worker job retries/dead-letters (A13/§10.23).",
                                   ["job_type"], registry=_registry)
                _anchor[name] = obj
        except Exception as _e:  # noqa: BLE001 - 指标不可用绝不阻断任务
            obj = None
            log.debug(f"worker job metric {name} unavailable: {type(_e).__name__}: {_e}")
        _worker_job_extra_metrics[name] = obj
        return obj


def refresh_worker_job_queue_gauge() -> None:
    """刷新 queued 深度 gauge（按 job_type）；失败只留痕。"""
    try:
        g = _worker_job_extra_metric(_JOB_QUEUE_GAUGE, "gauge")
        if g is None:
            return
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT job_type, COUNT(*) FROM grape_t_sandbox_worker_jobs "
                      "WHERE status='queued' GROUP BY job_type")
            rows = c.fetchall() or []
        for job_type, count in rows:
            g.labels(job_type=str(job_type or "probe")[:16]).set(int(count or 0))
    except Exception as _e:  # noqa: BLE001
        log.debug(f"worker job queue gauge skipped: {type(_e).__name__}: {_e}")


def sandbox_worker_job_snapshot() -> list:
    """A13/§10.23：抓取侧队列快照 —— 按 job_type 的 queued / lease_expired 计数。

    只用台账既有列（status / job_type / lease_until），不扫 payload；
    异常上抛，由 ``collect_sandbox_worker_job_metrics`` 统一吞掉并留痕。
    """
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with db_registry.cursor_for("mgmt") as c:
        c.execute(
            "SELECT job_type, "
            "SUM(CASE WHEN status='queued' THEN 1 ELSE 0 END) AS queued, "
            "SUM(CASE WHEN status='running' AND lease_until IS NOT NULL "
            "         AND lease_until <> '' AND lease_until < ? THEN 1 ELSE 0 END) "
            "AS lease_expired "
            "FROM grape_t_sandbox_worker_jobs GROUP BY job_type", (now,))
        rows = c.fetchall() or []
    return [{"job_type": str(r[0] or "unknown"), "queued": int(r[1] or 0),
             "lease_expired": int(r[2] or 0)} for r in rows]


def refresh_sandbox_worker_job_gauges() -> None:
    """A13/§10.23：抓取时把队列深度 / 过期租约写进 kernel 指标（失败只留痕）。

    注册点唯一在 ``src.kernel.sandbox_worker_metrics.install``；这里只做
    DB → ``set_queue_depth`` / ``set_lease_expired`` 的接线，绝不自行创建
    collector（同名重复注册会让 /metrics 整包 500）。
    """
    try:
        from src.kernel import sandbox_worker_metrics as _metrics
        for row in sandbox_worker_job_snapshot() or []:
            _metrics.set_queue_depth(row.get("job_type"), row.get("queued"))
            _metrics.set_lease_expired(row.get("job_type"), row.get("lease_expired"))
    except Exception as _e:  # noqa: BLE001 - 采样失败不得拖垮 /metrics
        log.debug(f"worker job gauges refresh skipped: {type(_e).__name__}: {_e}")


def _record_worker_job_claim(seconds: float) -> None:
    """claim 往返耗时；收集器唯一定义在 kernel（标签 ["job_type"]）。"""
    try:
        from src.kernel import sandbox_worker_metrics as _swm

        _swm.observe_claim("claim", seconds)
    except Exception as _e:  # noqa: BLE001
        log.debug(f"worker job claim histogram skipped: {_e}")


def _record_worker_job_duration(job_id: str, job_type: str, status: str) -> None:
    """claim(stated_at) → report 的耗时直方图；读不到 started_at 时跳过。"""
    try:
        h = _worker_job_extra_metric(_JOB_DURATION_HIST, "histogram")
        if h is None:
            return
        from datetime import datetime, timezone
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT started_at FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
            row = c.fetchone()
        raw = str((row or [""])[0] or "")
        if not raw:
            return
        _started = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if _started.tzinfo is None:
            _started = _started.replace(tzinfo=timezone.utc)
        secs = (datetime.now(timezone.utc) - _started).total_seconds()
        h.labels(job_type=str(job_type or "probe")[:16],
                 status=str(status or "")[:16]).observe(max(0.0, secs))
    except Exception as _e:  # noqa: BLE001
        log.debug(f"worker job duration histogram skipped: {_e}")


def _bump_job_retry_metric(job_type: str) -> None:
    try:
        cnt = _worker_job_extra_metric(_JOB_RETRY_COUNTER, "counter")
        if cnt is not None:
            cnt.labels(job_type=str(job_type or "probe")[:16]).inc()
    except Exception as _e:  # noqa: BLE001
        log.debug(f"job retry metric skipped: {_e}")


def _bump_job_dead_letter_metric(job_type: str) -> None:
    try:
        cnt = _worker_job_extra_metric(_JOB_DLQ_COUNTER, "counter")
        if cnt is not None:
            cnt.labels(job_type=str(job_type or "probe")[:16]).inc()
    except Exception as _e:  # noqa: BLE001
        log.debug(f"job dead-letter metric skipped: {_e}")


def new_worker_job_trace_id() -> str:
    """A13：worker job 的兜底 trace_id（16 hex，仅在 OTel 未启用/span 无效时使用）。

    OTel 已配置时由 ``enqueue_sandbox_worker_job`` 用真实 span 的 32 hex trace id
    覆盖本值，并把 W3C ``traceparent`` 写进 ``payload_json._traceparent``；未配置
    时这里保证日志/结果仍有一个可核对的 ID（no-op 不得影响主流程）。
    """
    return uuid.uuid4().hex[:16]


def _worker_job_trace_context(job_id: str) -> tuple[str, str]:
    """读 job payload 里的 (trace_id, traceparent)，供 report 侧恢复父上下文。

    只读 payload_json 一列；表/列缺失或 JSON 非法一律返回 ("", "")——A13 埋点
    失败绝不能挡住 report。返回值里的 traceparent 是裸 W3C 头值。
    """
    try:
        import json as _json
        with db_registry.cursor_for("mgmt") as _c:
            _c.execute("SELECT payload_json FROM grape_t_sandbox_worker_jobs WHERE id=?",
                       (job_id,))
            _row = _c.fetchone()
        _payload = _json.loads((_row[0] if _row else "") or "{}")
        if not isinstance(_payload, dict):
            return "", ""
        return (str(_payload.get("_trace_id") or ""),
                str(_payload.get("_traceparent") or ""))
    except Exception:  # noqa: BLE001 — 埋点失败 fail-open
        return "", ""


def enqueue_sandbox_worker_job(provider_id: str, job_type: str, created_by: str = "",
                               template_ref: str = "", payload: dict | None = None,
                               claim_credential_id: int = 0,
                               dedupe_active: bool = False) -> str:
    """Queue a management job for a worker (health/scan); no control-plane Cube call.

    ``claim_credential_id`` > 0 表示「该 job 只允许这张凭据（这台 Worker）claim」，
    默认 0 = 不限定（历史 job 语义不变）。

    ``dedupe_active`` = True 时同 provider/job_type 已有 queued/running 行则复用其 id
    （INSERT ... WHERE NOT EXISTS 与入队同事务，跨副本也不会建出两条活跃行）。

    A13：入队是这条 trace 的根 span（``worker_job.enqueue``）。OTel 已配置时用
    span 的真实 trace id 覆盖 ``_trace_id``，并把 W3C traceparent 写进
    ``payload_json._traceparent``；未配置时 span=no-op，仅保留 16 hex 兜底 ID。
    """
    import json
    from datetime import datetime, timezone
    from src.kernel.otel import current_trace_id, feature_span, traceparent_header
    from src.kernel.sandbox_uid import new_row_uid
    jid = new_row_uid()
    now = datetime.now(timezone.utc).isoformat()
    _job_type = str(job_type or "probe").strip().lower()[:16]
    from src.kernel.worker_job_contract import ALL_JOB_TYPES
    if _job_type not in ALL_JOB_TYPES:
        raise ValueError(f"unknown sandbox worker job_type: {_job_type!r}")
    _payload = dict(payload or {})
    _trace_id = new_worker_job_trace_id()
    with feature_span("worker_job.enqueue", {
            "feature": "worker_job", "operation": "enqueue",
            "provider_id": str(provider_id or ""), "job_type": _job_type,
            "job_id": jid}) as _span:
        _span_trace_id = current_trace_id(_span)
        if _span_trace_id:
            _trace_id = _span_trace_id
        _payload["_trace_id"] = _trace_id
        _traceparent = traceparent_header(_span)
        if _traceparent:
            _payload["_traceparent"] = _traceparent
        try:
            if _span is not None and _span.is_recording():
                _span.set_attribute("trace_id", _trace_id)
        except Exception as _e:  # noqa: BLE001
            logging.getLogger(__name__).debug("span trace_id attribute failed: %s", _e)
        with db_registry.cursor_for("mgmt", write=True) as c:
            if dedupe_active:
                c.execute(
                    "INSERT INTO grape_t_sandbox_worker_jobs "
                    "(id, provider_id, template_db_id, template_ref, status, created_by, "
                    "created_at, updated_at, job_type, payload_json, claim_credential_id) "
                    "SELECT ?,?,?,?,?,?,?,?,?,?,? FROM (SELECT 1) AS _one WHERE NOT EXISTS ("
                    "SELECT 1 FROM grape_t_sandbox_worker_jobs WHERE provider_id=? "
                    "AND job_type=? AND status IN ('queued','running'))",
                    (jid, provider_id, "", str(template_ref or ""), "queued",
                     created_by or "admin", now, now, _job_type,
                     json.dumps(_payload, ensure_ascii=False),
                     int(claim_credential_id or 0), provider_id, _job_type))
                if int(c.rowcount or 0) != 1:
                    c.execute("SELECT id FROM grape_t_sandbox_worker_jobs "
                              "WHERE provider_id=? AND job_type=? "
                              "AND status IN ('queued','running') "
                              "ORDER BY created_at DESC LIMIT 1", (provider_id, _job_type))
                    _row = c.fetchone()
                    return str(_row[0]) if _row else ""
            else:
                c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                          "(id, provider_id, template_db_id, template_ref, status, created_by, "
                          "created_at, updated_at, job_type, payload_json, claim_credential_id) "
                          "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                          (jid, provider_id, "", str(template_ref or ""), "queued",
                           created_by or "admin", now, now, _job_type,
                           json.dumps(_payload, ensure_ascii=False),
                           int(claim_credential_id or 0)))
    # A13：入队即计数（job_type/enqueued）；指标失败绝不回滚已入队 job。
    _bump_worker_job_metric(_job_type, "enqueued")
    refresh_worker_job_queue_gauge()
    log.info(f"[worker-job] enqueued job={jid} type={_job_type} "
             f"provider={provider_id} trace_id={_trace_id}")
    return jid


def get_sandbox_worker_job(job_id: str) -> dict:
    with db_registry.cursor_for("mgmt") as c:
        try:
            c.execute("SELECT id, provider_id, status, result_json, error, claimed_by, "
                      "job_type, created_at, updated_at, attempt, max_attempts, "
                      "next_attempt_at, dead_letter_at, lease_until, started_at, finished_at, "
                      "worker_version, payload_json, claim_credential_id "
                      "FROM grape_t_sandbox_worker_jobs WHERE id=?",
                      (job_id,))
            row = c.fetchone()
        except Exception:
            # 兼容未迁移旧库（缺 payload_json/claim_credential_id 列）：基础列照常可读。
            c.execute("SELECT id, provider_id, status, result_json, error, claimed_by, "
                      "job_type, created_at, updated_at, attempt, max_attempts, "
                      "next_attempt_at, dead_letter_at, lease_until, started_at, finished_at, "
                      "worker_version FROM grape_t_sandbox_worker_jobs WHERE id=?",
                      (job_id,))
            row = c.fetchone()
        if not row:
            return {}
        import json
        try:
            result = json.loads(row[3] or "{}")
        except Exception:
            result = {}
        try:
            payload = json.loads(row[17] or "{}") if len(row) > 17 else {}
        except Exception:
            payload = {}
        return {"job_id": row[0], "provider_id": row[1], "status": row[2] or "",
                "result": result, "error": row[4] or "", "claimed_by": row[5] or "",
                "job_type": row[6] or "probe", "created_at": row[7] or "",
                "updated_at": row[8] or "", "attempts": int(row[9] or 0),
                "max_attempts": int(row[10] or 0) if len(row) > 10 else 0,
                "next_attempt_at": (row[11] or "") if len(row) > 11 else "",
                "dead_letter": str(row[2] or "") == "dead_letter",
                "dead_letter_at": (row[12] or "") if len(row) > 12 else "",
                "lease_until": (row[13] or "") if len(row) > 13 else "",
                "started_at": (row[14] or "") if len(row) > 14 else "",
                "finished_at": (row[15] or "") if len(row) > 15 else "",
                "worker_version": (row[16] or "") if len(row) > 16 else "",
                "payload": payload if isinstance(payload, dict) else {},
                "claim_credential_id": (int(row[18] or 0) if len(row) > 18 else 0)}

def run_sandbox_worker_job(provider_id: str, job_type: str, created_by: str = "",
                           timeout_sec: int = 120, template_ref: str = "",
                           payload: dict | None = None, *,
                           reply_wait_sec: int | None = None,
                           pending_on_timeout: bool = False) -> dict:
    """Queue a management job and wait for the Worker result (control-plane no Cube API).

    A4：**请求内等待**与 **job 自身超时**解耦。
    - ``reply_wait_sec``：请求线程最多等多久（默认 ``WORKER_SYNC_REPLY_WAIT_SEC``=5s）；
      它是请求侧上界，不是 job 的存活期——job 仍在队列/租约里按 ``timeout_sec`` 跑。
    - ``pending_on_timeout=True``：等满上界仍无回执时不判失败，返回
      ``{"ok": True, "pending": True, "status": "queued", "job_id": ...,
      "reason": "WORKER_REPLY_PENDING"}``，由调用方以 additive 字段回 200，
      前端按 job_id 轮询（契约零破坏：状态码与字段名都不变）。
    - 默认（``pending_on_timeout=False``）保持既有语义：超时返回 ok=False。
    """
    import time
    jid = enqueue_sandbox_worker_job(provider_id, job_type, created_by,
                                     template_ref=template_ref, payload=payload)
    _job_timeout = max(5, int(timeout_sec or 120))
    if reply_wait_sec is None:
        from src.kernel import worker_job_contract as _ct
        _reply_wait = _ct.sync_reply_wait_sec()
    else:
        _reply_wait = max(0, int(reply_wait_sec))
    _budget = min(_reply_wait, _job_timeout) if pending_on_timeout else _job_timeout
    if pending_on_timeout and _budget <= 0:
        # A4-hard：默认不等待——入队即 additive 返回 queued（P95 = 入队 DB 写）。
        return {"ok": True, "pending": True, "status": "queued", "job_id": jid,
                "reason": "WORKER_REPLY_PENDING", "result": {}}
    deadline = time.time() + _budget
    while time.time() < deadline:
        job = get_sandbox_worker_job(jid) or {}
        if job.get("status") == "succeeded":
            return {"ok": True, "job_id": jid, "result": job.get("result") or {}}
        if job.get("status") == "failed":
            return {"ok": False, "job_id": jid, "error": job.get("error") or "worker job failed"}
        time.sleep(0.5)
    if pending_on_timeout:
        # A4：请求侧上界到点 → additive queued（job 继续等 Worker，不判失败/不 502）。
        return {"ok": True, "pending": True, "status": "queued", "job_id": jid,
                "reason": "WORKER_REPLY_PENDING", "result": {}}
    return {"ok": False, "job_id": jid, "error": "worker job timed out"}


# ── 文档 §10.23：job 可靠性 / DLQ / 能力协商 / 指标（mgmt 单一写者）───────────
def has_pending_sandbox_worker_jobs(provider_ids) -> bool:
    """Provider 集合里是否有 queued/running 的 worker job（claim 空转闸）。

    ``probe-jobs/claim`` 在算容量快照之前先问这一条：空队列时容量（沙箱台账 +
    agent_tasks 跨域读）纯属浪费。包含 running 是为了不饿死租约过期重排——
    claim 的 requeue 步骤只在真正执行 claim 时发生，只看 queued 会永久跳过重排。
    """
    ids = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not ids:
        return False
    ph = ",".join("?" * len(ids))
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT 1 FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id IN (" + ph + ") "
                  "AND status IN ('queued','running') LIMIT 1", tuple(ids))
        return bool(c.fetchone())


def queued_sandbox_worker_job_types(provider_ids) -> list:
    """Provider 集合里当前 queued 的 job_type（claim 空结果的 reason 依据）。"""
    ids = [str(x) for x in (provider_ids or []) if x]
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT DISTINCT job_type FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id IN (" + ph + ") AND status='queued'", tuple(ids))
        return [str(r[0] or "") for r in (c.fetchall() or []) if str(r[0] or "")]


def list_dead_letter_sandbox_worker_jobs(provider_id: str = "", limit: int = 100) -> list:
    """列出 dead_letter job（运维排查/重投入口）。"""
    _limit = max(1, min(500, int(limit or 100)))
    _sql = ("SELECT id, provider_id, job_type, attempt, max_attempts, error, "
            "dead_letter_at, created_at, updated_at FROM grape_t_sandbox_worker_jobs "
            "WHERE status='dead_letter'")
    _args = []
    if provider_id:
        _sql += " AND provider_id=?"
        _args.append(str(provider_id))
    _sql += " ORDER BY dead_letter_at DESC LIMIT ?"
    _args.append(_limit)
    with db_registry.cursor_for("mgmt") as c:
        c.execute(_sql, tuple(_args))
        rows = c.fetchall() or []
    return [{"job_id": r[0], "provider_id": r[1], "job_type": r[2] or "probe",
             "attempts": int(r[3] or 0), "max_attempts": int(r[4] or 0),
             "error": r[5] or "", "dead_letter_at": r[6] or "",
             "created_at": r[7] or "", "updated_at": r[8] or "",
             "dead_letter": True} for r in rows]


def redrive_sandbox_worker_job(job_id: str, *, operator: str = "") -> dict:
    """手动重投 dead_letter/failed job：重置 attempt 与退避，回到 queued。

    只允许重投终态失败行；queued/running/succeeded 一律 409（避免重复执行）。
    """
    import json
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT provider_id, job_type, status, attempt, error, payload_json "
                  "FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        row = c.fetchone()
        if not row:
            return {}
        _status = str(row[2] or "")
        if _status not in ("dead_letter", "failed"):
            return {"job_id": job_id, "status": _status, "redriven": False,
                    "error": f"job status={_status} is not redrivable"}
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='queued', attempt=0, "
            "claimed_by='', claim_credential_id=0, claimed_at='', lease_until='', "
            "started_at='', finished_at='', next_attempt_at='', dead_letter_at='', "
            "error='', result_json='', updated_at=? WHERE id=? AND status=?",
            (now, job_id, _status))
        if int(c.rowcount or 0) != 1:
            return {"job_id": job_id, "status": _status, "redriven": False,
                    "error": "state changed concurrently"}
        if str(row[1] or "") == "validate_cred":
            # [P1-2] redrive 只把 job 拉回 queued 不够：claim_eligibility 的
            # validate_cred 分支只领 pending/validating（及 DevBox legacy ''），
            # invalid 的 Provider 会让重投的 job 永远领不到。这里同事务解除闸门。
            _pid = str(row[0] or "")
            from src.domains.mgmt.provider_validation import config_fingerprint
            _fp = config_fingerprint(_pid, cursor=c)
            if _fp:
                # 配置可能在 job 死掉后修过：把 payload 的指纹刷新为当前配置，
                # 否则 Worker 回报的还是旧指纹，apply_result 会按 stale 丢弃，
                # Provider 永远停在 pending（redrive 白投一次）。
                try:
                    _pj = json.loads((row[5] if len(row) > 5 else "") or "{}")
                except Exception:
                    _pj = {}
                if not isinstance(_pj, dict):
                    _pj = {}
                if str(_pj.get("config_fingerprint") or "") != _fp:
                    _pj["config_fingerprint"] = _fp
                    c.execute("UPDATE grape_t_sandbox_worker_jobs SET payload_json=?, "
                              "updated_at=? WHERE id=?",
                              (json.dumps(_pj, ensure_ascii=False), now, job_id))
            c.execute(
                "UPDATE grape_t_sandbox_provider_config SET validation_status='pending', "
                "validation_error='', validated_at='', updated_at=? "
                "WHERE id=? AND COALESCE(validation_status,'')<>'pending'",
                (now, _pid))
        _probe_job_event(c, job_id, row[0], "redriven", operator,
                         {"from_status": _status, "previous_error": str(row[4] or "")[:200]})
    _bump_worker_job_metric(str(row[1] or "probe"), "redriven")
    log.info(f"[worker-job] redriven job={job_id} from={_status} by={operator or '-'}")
    return {"job_id": job_id, "provider_id": row[0], "job_type": row[1] or "probe",
            "status": "queued", "redriven": True, "attempts": 0}


def reconcile_sandbox_scan_result(provider_id: str, live_templates, *,
                                  actor: str = "", now: str = "",
                                  truncated: bool = False) -> dict:
    """把 Worker scan 快照应用到模板台账（纯 DB 写，不触平台 API）。

    scan 只刷新源状态与新增登记，不改治理态（review_status/enabled/probe_status）。
    新增模板按凭据 scope 走 ``template_policy_for_scope``：user/repo 直接
    published/enabled=1，global 保持 draft/enabled=0；已删除墓碑命中的模板不再登记。
    ``truncated=True`` 时未出现在快照中的模板不做 missing 判定。
    返回 {scanned, valid, added, updated, disabled, truncated}，供 scan job 与 API 回填。
    """
    from datetime import datetime, timezone
    from src.kernel.mysql_compat import get_db_backend
    from src.kernel.sandbox_uid import new_row_uid

    _now = now or datetime.now(timezone.utc).isoformat()
    _actor = actor or "worker-scan"
    scanned = [t for t in (live_templates or []) if isinstance(t, dict)]
    valid = [t for t in scanned if t.get("template_id")
             and str(t.get("status", "")).lower() in ("ready", "ok")]
    if not valid:
        return {"scanned": len(scanned), "valid": 0, "added": 0,
                "updated": 0, "disabled": 0, "skipped": "empty scan",
                "truncated": bool(truncated)}
    _live = {}
    for t in valid:
        _tid = str(t.get("template_id") or "")
        if _tid:
            _live[_tid] = t
    _status_map = {str(t.get("template_id") or ""): str(t.get("status") or "").lower()
                   for t in scanned}
    _scope = sandbox_provider_scope(provider_id)
    _policy = template_policy_for_scope(_scope)
    _visibility = sandbox_template_visibility_for_scope(_scope)
    _tombstones = sandbox_template_tombstone_ids(provider_id)
    added = updated = disabled = 0
    added_ids: list[str] = []
    existing_ids: list[str] = []
    _alias_map = {str(t.get("template_id") or ""): str(t.get("alias") or t.get("name") or "")
                  for t in valid}
    _name_map = {str(t.get("template_id") or ""): str(t.get("name") or t.get("alias") or "")
                 for t in valid}
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT id, template_id, description, missing_since, name "
                  "FROM grape_t_sandbox_templates WHERE provider_id=?", (provider_id,))
        _existing = list(c.fetchall() or [])
        for _row_id, _tid, _desc, _missing, _row_name in _existing:
            _tid = str(_tid)
            _desc = str(_desc or "")
            _name_map[_tid] = str(_row_name or _alias_map.get(_tid) or "")
            if _tid not in _live:
                if truncated:
                    continue
                _source_status = _status_map.get(_tid) or ""
                if _source_status and _source_status not in ("failed", "missing", "deleted"):
                    c.execute(
                        "UPDATE grape_t_sandbox_templates SET source_status=?, "
                        "source_checked_at=?, missing_since='', updated_at=?, updated_by=? "
                        "WHERE id=?",
                        (_source_status, _now, _now, _actor, _row_id))
                    continue
                _src = "failed" if _source_status == "failed" else "missing"
                c.execute(
                    "UPDATE grape_t_sandbox_templates SET source_status=?, "
                    "source_checked_at=?, "
                    "missing_since=CASE WHEN missing_since='' THEN ? ELSE missing_since END, "
                    "updated_at=?, updated_by=? WHERE id=?",
                    (_src, _now, _now, _now, _actor, _row_id))
                continue
            _new_desc = str(_live[_tid].get("description") or "")
            c.execute(
                "UPDATE grape_t_sandbox_templates SET source_status='ready', last_seen_at=?, "
                "source_checked_at=?, missing_since='', "
                "description=CASE WHEN ?!='' THEN ? ELSE description END, "
                "updated_at=? WHERE id=?",
                (_now, _now, _new_desc, _new_desc, _now, _row_id))
            updated += 1
            existing_ids.append(_tid)
        _existing_ids = {str(_r[1]) for _r in _existing}
        for t in valid:
            tid = str(t["template_id"])
            if tid in _existing_ids or tid in _tombstones:
                continue
            c.execute(
                f"{_ignore_verb()} INTO grape_t_sandbox_templates "
                "(id, name, provider_id, template_id, alias, description, preinstalled, "
                "disk_size_mb, enabled, source, review_status, visibility, template_uid, "
                "source_status, last_seen_at, source_checked_at, created_at, updated_at, created_by) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_row_uid(), t.get("name") or t.get("alias") or tid, provider_id, tid, "",
                 t.get("description", ""), "{}", 0, int(_policy.initial_enabled or 0),
                 "worker-scan", _policy.initial_review_status, _visibility,
                 new_row_uid(), "ready", _now, _now, _now, _now, _actor))
            if int(c.rowcount or 0):
                added += int(c.rowcount or 0)
                added_ids.append(tid)
                _existing_ids.add(tid)
    if _scope in ("user", "repo"):
        try:
            schedule_sandbox_template_probe_jobs(provider_id, scope=_scope)
        except Exception as _se:  # noqa: BLE001 - 排程失败不阻断 scan 结果落库
            log.warning(f"sandbox scan probe schedule failed provider={provider_id}: {_se}")

    def _brief(ids):
        return [{"template_id": i, "name": _name_map.get(i, ""),
                 "alias": _alias_map.get(i, "")} for i in ids]

    return {"scanned": len(scanned), "valid": len(valid), "added": added,
            "updated": updated, "disabled": disabled, "truncated": bool(truncated),
            "added_templates": _brief(added_ids),
            "existing_templates": _brief(existing_ids)}


# ── grape-context storage wrappers ──

def grape_context_target_get(*args, **kwargs):
    from src.domains.mgmt.grape_context_store import grape_context_target_get as _impl

    return _impl(*args, **kwargs)

def grape_context_target_list(*args, **kwargs):
    from src.domains.mgmt.grape_context_store import grape_context_target_list as _impl

    return _impl(*args, **kwargs)

def grape_context_target_upsert(target_key, enabled, sources_json, base_branch=""):
    from src.domains.mgmt.grape_context_store import grape_context_target_upsert as _impl

    return _impl(target_key, enabled, sources_json, base_branch)

def grape_context_target_publish_next_retry_at(*args, **kwargs):
    from src.domains.mgmt.grape_context_store import grape_context_target_publish_next_retry_at as _impl

    return _impl(*args, **kwargs)

def grape_context_target_record_publish_failure(target_key, delay_seconds, error, now):
    from src.domains.mgmt.grape_context_store import grape_context_target_record_publish_failure as _impl

    return _impl(target_key, delay_seconds, error, now)

def grape_context_target_record_publish_permanent_failure(target_key, error):
    from src.domains.mgmt.grape_context_store import grape_context_target_record_publish_permanent_failure as _impl

    return _impl(target_key, error)

def grape_context_target_publish_blocked(target_key):
    from src.domains.mgmt.grape_context_store import grape_context_target_publish_blocked as _impl

    return _impl(target_key)

def grape_context_target_clear_publish_failure(target_key):
    from src.domains.mgmt.grape_context_store import grape_context_target_clear_publish_failure as _impl

    return _impl(target_key)

def grape_context_queue_upsert_pending(item, min_interval, now):
    from src.domains.mgmt.grape_context_store import grape_context_queue_upsert_pending as _impl

    return _impl(item, min_interval, now)

def grape_context_queue_upsert_evolution(*args, **kwargs):
    from src.domains.mgmt.grape_context_store import grape_context_queue_upsert_evolution as _impl

    return _impl(*args, **kwargs)

def grape_context_queue_claim_due(*args, **kwargs):
    from src.domains.mgmt.grape_context_store import grape_context_queue_claim_due as _impl

    return _impl(*args, **kwargs)

def grape_context_queue_mark_ready(item_id, source_hash, generated_json, files_json,
                                    aggregate_delta_json, now, lease=None):
    from src.domains.mgmt.grape_context_store import grape_context_queue_mark_ready as _impl

    return _impl(item_id, source_hash, generated_json, files_json,
                 aggregate_delta_json, now, lease)

def grape_context_queue_fail(item_id, attempts, next_retry_at, error, now, lease=None):
    from src.domains.mgmt.grape_context_store import grape_context_queue_fail as _impl

    return _impl(item_id, attempts, next_retry_at, error, now, lease)

def grape_context_queue_delete(item_id, lease=None):
    from src.domains.mgmt.grape_context_store import grape_context_queue_delete as _impl

    return _impl(item_id, lease)

def grape_context_queue_delete_batch(item_ids):
    from src.domains.mgmt.grape_context_store import grape_context_queue_delete_batch as _impl

    return _impl(item_ids)

def grape_context_queue_list_ready(*args, **kwargs):
    from src.domains.mgmt.grape_context_store import grape_context_queue_list_ready as _impl

    return _impl(*args, **kwargs)

def grape_context_queue_aggregate_due(*args, **kwargs):
    from src.domains.mgmt.grape_context_store import grape_context_queue_aggregate_due as _impl

    return _impl(*args, **kwargs)

def grape_context_queue_mark_aggregate_done(target_key, kind, now, next_due_at):
    from src.domains.mgmt.grape_context_store import grape_context_queue_mark_aggregate_done as _impl

    return _impl(target_key, kind, now, next_due_at)

def grape_context_queue_request_aggregate(target_key, kind, now):
    from src.domains.mgmt.grape_context_store import grape_context_queue_request_aggregate as _impl

    return _impl(target_key, kind, now)

def grape_context_queue_defer_aggregate(target_key, kind, next_due_at):
    from src.domains.mgmt.grape_context_store import grape_context_queue_defer_aggregate as _impl

    return _impl(target_key, kind, next_due_at)

def grape_context_queue_stats():
    from src.domains.mgmt.grape_context_store import grape_context_queue_stats as _impl

    return _impl()

def grape_context_webhook_enqueue(repo_key, provider, event_header, delivery_id, payload_json):
    from src.domains.mgmt.grape_context_store import grape_context_webhook_enqueue as _impl

    return _impl(repo_key, provider, event_header, delivery_id, payload_json)

def grape_context_webhook_claim(*args, **kwargs):
    from src.domains.mgmt.grape_context_store import grape_context_webhook_claim as _impl

    return _impl(*args, **kwargs)

def grape_context_webhook_finish(event_id, lease):
    from src.domains.mgmt.grape_context_store import grape_context_webhook_finish as _impl

    return _impl(event_id, lease)

def grape_context_webhook_fail(*args, **kwargs):
    from src.domains.mgmt.grape_context_store import grape_context_webhook_fail as _impl

    return _impl(*args, **kwargs)

def grape_context_webhook_purge(cutoff):
    from src.domains.mgmt.grape_context_store import grape_context_webhook_purge as _impl

    return _impl(cutoff)

def grape_context_configured_repo_keys():
    from src.domains.mgmt.grape_context_store import grape_context_configured_repo_keys as _impl

    return _impl()



def managed_repo_keys_lookup(keys) -> frozenset[str] | None:
    """mgmt 归属 managed_repos 的定向 repo_key 查询（A11：查询只留 mgmt 域）。

    返回命中的原始 repo_key 集合（保留存储写法，调用方自行做大小写归一）；
    数据库异常返回 None（调用方按不可用处理）。
    """
    import logging as _logging
    normalized = tuple(sorted({
        str(k or "").strip().lower() for k in (keys or ()) if str(k or "").strip()
    }))
    if not normalized:
        return frozenset()
    try:
        from src.kernel.owner_db import owner_db as _owner_db, owner_lock as _owner_lock
        with _owner_lock("mgmt"):
            cursor = _owner_db("mgmt").cursor()
            placeholders = ",".join("?" * len(normalized))
            rows = cursor.execute(
                f"SELECT repo_key FROM managed_repos WHERE LOWER(repo_key) IN ({placeholders})",
                normalized,
            ).fetchall()
        return frozenset(
            str(row[0] or "").strip() for row in rows if str(row[0] or "").strip()
        )
    except Exception:
        _logging.getLogger(__name__).warning(
            "managed_repo_keys_lookup projection query failed", exc_info=True)
        return None


try:
    from src.kernel.subgroup_routing import install_managed_repo_keys_loader as _install_loader
    _install_loader(managed_repo_keys_lookup)
except (ImportError, AttributeError, RuntimeError, TypeError) as _exc:
    import logging as _logging
    _logging.getLogger(__name__).warning(
        "managed repo keys projection loader registration failed: %s", _exc)
