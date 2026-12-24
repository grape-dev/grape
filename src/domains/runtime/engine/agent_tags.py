import json
from datetime import datetime, timezone

from src.kernel.config import log

_KNOWN_SCOPES = ("global", "user", "repo")


def derive_agent_tags(engine_name: str, cred_scope: str, scene_tags,
                        engine_type: str = "") -> list:
    # ``all`` is the explicit wildcard role: a freshly registered engine has no
    # role rows beyond derived tags, and claim layer ① requires either its
    # agent_type or ``all``. Without this row a user-level worker is online but
    # can never claim its first pipeline task.
    tags = ["all"]
    name = ((engine_type or "") or engine_name or "").strip().lower()
    if name:
        tags.append(f"engine:{name}")
    scope = (cred_scope or "global").strip().lower()
    if scope not in _KNOWN_SCOPES:
        scope = "global"
    tags.append(f"scope:{scope}")
    scene_list = []
    if isinstance(scene_tags, str):
        try:
            scene_list = json.loads(scene_tags) if scene_tags else []
        except Exception:
            scene_list = []
    elif isinstance(scene_tags, list):
        scene_list = scene_tags
    if not isinstance(scene_list, list):
        scene_list = []
    for t in scene_list:
        v = str(t or "").strip().lower()
        if v:
            tags.append(f"scene:{v}")
    if not any(t.startswith("scene:") for t in tags):
        tags.append("scene:default")
    return tags


def _upsert_capability(c, rid: int, tag: str, now: str, engine_uid: str) -> None:
    """写一条派生 capability；重复键用 upsert，不产生 Duplicate entry WARNING。

    ``engine_capabilities`` 的唯一键是 (runtime_id, tag)。旧实现对 ``all``（无冒号）
    只 DELETE 冒号行、再无条件 INSERT——第二次心跳就撞 ``<rid>-all`` 唯一键，
    每轮一条 WARNING。这里按方言 upsert；SQLite 用 INSERT OR REPLACE（幂等）。
    """
    from src.kernel.mysql_compat import get_db_backend

    if get_db_backend() == "mysql":
        c.execute(
            "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, priority, "
            "enabled, created_at, updated_at, engine_uid) VALUES (?,?,1,50,1,?,?,?) "
            "ON DUPLICATE KEY UPDATE enabled=1, updated_at=VALUES(updated_at), "
            "engine_uid=VALUES(engine_uid)",
            (rid, tag, now, now, engine_uid or None))
    else:
        c.execute(
            "INSERT OR REPLACE INTO engine_capabilities (runtime_id, tag, max_concurrent, "
            "priority, enabled, created_at, updated_at, engine_uid) VALUES (?,?,1,50,1,?,?,?)",
            (rid, tag, now, now, engine_uid or None))


def sync_derived_agent_tags(c, rid: int, engine_name: str, cred_scope: str,
                            scene_tags, engine_uid: str = "",
                            engine_type: str = "") -> list:
    # 场景列表可能带重复项；去重后再写，避免同一 (runtime_id, tag) 重复 INSERT。
    derived = list(dict.fromkeys(
        derive_agent_tags(engine_name, cred_scope, scene_tags, engine_type=engine_type)))
    try:
        # 心跳高频路径写放大防护：派生集与现有派生行一致且快照已同步 → 跳过写
        # （注册/心跳幂等语义不变；变更时才落 DELETE+upsert；快照列缺失降级继续写）
        try:
            _all = [r[0] for r in c.execute(
                "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1",
                (rid,)).fetchall()]
            # 只比较本函数拥有的派生行（all + 冒号维度），手工角色标签不参与。
            existing = [t for t in _all if str(t or "") == "all" or ":" in str(t or "")]
            _snap_row = c.execute("SELECT agent_tags FROM agent_runtimes WHERE id=?",
                                  (rid,)).fetchone()
            try:
                snapshot_now = json.loads(_snap_row[0]) if (_snap_row and _snap_row[0]) else []
            except Exception:
                snapshot_now = []
            if sorted(existing) == sorted(derived) and isinstance(snapshot_now, list) \
                    and sorted(set(snapshot_now)) == sorted({str(t or "") for t in _all}):
                return derived
        except Exception:
            pass
        # 只删本函数拥有的派生行（all 与冒号维度），不碰手工角色标签。
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id=? "
                  "AND (tag LIKE '%:%' OR tag='all')", (rid,))
        now = datetime.now(timezone.utc).isoformat()
        for tag in derived:
            _upsert_capability(c, rid, tag, now, engine_uid)
        _rows = c.execute(
            "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1", (rid,)).fetchall()
        snapshot = sorted({r[0] for r in _rows if r[0]})
        c.execute("UPDATE agent_runtimes SET agent_tags=? WHERE id=?",
                  (json.dumps(snapshot, ensure_ascii=False), rid))
    except Exception as e:
        # 未迁移旧库（缺列/缺表）降级：派生失败不阻断注册/心跳主流程
        log.warning(f"sync_derived_agent_tags failed for runtime {rid}: {e}")
        return derived
    return derived


def load_engine_tags(c, rid: int) -> set:
    try:
        rows = c.execute(
            "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1", (rid,)).fetchall()
        return {str(r[0] or "").strip().lower() for r in rows if r[0]}
    except Exception as e:
        log.warning(f"load_engine_tags failed for runtime {rid}: {e}")
        return set()
