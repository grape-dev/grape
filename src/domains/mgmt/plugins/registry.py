"""插件注册表（Issue #1089 插件市场-C1）：plugin.json 清单解析、安装/卸载、查询。

挂点⑤（plugin.json bundled_skills）：安装插件时为捆绑技能建映射与技能行，
技能市场据 grape_t_plugin_skill 标注"来自插件 X"；卸载时联动解除。

挂点①（应用场景凭据协商）消费 credentials 声明：get_plugin() 供
scenes._collect_plugin_credential_requirements 查询凭据字段。

判定纪律（Issue #5431 固化，改查询前先读）：
- 市场表不答安装（在架≠已装）：`grape_t_plugin` 是市场表，status 枚举仅
  active/superseded/revoked，只回答「是否在架」；安装事实只查本模块维护的
  安装注册表 `grape_t_plugin_registry`（status='installed' 才是已装）。
  `plugin_skill_source_map` 曾 JOIN 市场表并过滤 status='installed'，条件
  永不命中 → 技能来源标注恒 false（#5431 根因）。
- 引擎自报不答事实：`agent_runtimes.installed_plugins` 是设备自报，只作
  健康/可用性信号，不得当作平台侧跨引擎的安装事实结论。
- 健康不翻状态：探测失败只降健康分/健康态，不得翻转安装状态；安装事实的
  增删只由 install/uninstall 链路改写。

Issue #5430（三清单口径统一·install 兼容层）：install 接受的清单既可能是注册表
口径，也可能是 A1 plugin.json 原始形态，解析时统一归一化到注册表存储口径：
- credentials：`[{key,label,required}]`（注册表）｜`[{name,...}]`（A1 列表）｜
  `{"NAME": {required,inject,scope,expiry}}`（A1 对象表）→ 一律 `{key,label,required}`；
- bundled_skills：`[{skill_name,...}]`（注册表）｜`[{name,path}]`（A1）→
  一律 `{skill_name,display_name,description,agent_type}`。
"""
from datetime import datetime, timezone
import json
import re

from src.kernel.config import log
from src.kernel.id_gen import uuid7_str
from src.kernel.plugin_scope import (INSTALL_SCOPE_BY_MARKET, normalize_scope_owner,
                                     visibility_sql as _visibility_sql)

try:
    from src.kernel.session_manager import db, db_lock
except Exception:  # pragma: no cover - worker 独立进程可能无主控 DB
    db = None
    db_lock = None

_PLUGIN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _credential_identity(item: dict) -> str:
    """凭据条目标识：注册表口径 `key` 优先，A1 口径回落 `name`。"""
    return str(item.get("key") or item.get("name") or "").strip()


def _credential_label(item: dict, key: str) -> str:
    """凭据展示名：`label` → `display_name` → `description` → 键名。"""
    for field in ("label", "display_name", "description"):
        value = str(item.get(field) or "").strip()
        if value:
            return value
    return key


def _normalize_credentials_input(raw_creds) -> list:
    """credentials 双形态归一化：A1 对象表展开为逐条列表（非法原样返回交校验）。"""
    if isinstance(raw_creds, dict):
        expanded = []
        for name, spec in raw_creds.items():
            if isinstance(spec, dict):
                expanded.append({**spec, "name": str(name)})
            else:  # 极简 A1 写法 {"NAME": true}
                expanded.append({"name": str(name), "required": bool(spec)})
        return expanded
    return raw_creds


def _bundled_skill_identity(item: dict) -> str:
    """捆绑技能标识：注册表口径 `skill_name` 优先，A1 口径回落 `name`。"""
    return str(item.get("skill_name") or item.get("name") or "").strip()


def parse_plugin_manifest(manifest: dict) -> tuple[dict, list[str]]:
    """解析并校验 plugin.json 清单，返回 (规范化 manifest, 错误列表)。

    plugin.json 字段：
      name(必填, 小写-连字符) / version / display_name / description / author
      credentials: [{key(必填), label, required}]（凭据声明，应用场景时协商配置）
      bundled_skills: [{skill_name(必填), display_name, description, agent_type}]

    Issue #5430：credentials / bundled_skills 同时接受 A1 plugin.json 形态
    （`{name,...}`、对象表、`{name,path}`），归一化到上面的注册表存储口径。
    """
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return {}, ["plugin.json 必须是 JSON 对象"]
    name = str(manifest.get("name", "")).strip()
    if not name:
        errors.append("name 字段不能为空")
    elif not _PLUGIN_NAME_RE.match(name):
        errors.append("name 仅允许小写字母、数字、连字符，且以字母/数字开头")
    version = str(manifest.get("version", "") or "1.0.0").strip()

    credentials = []
    raw_creds = _normalize_credentials_input(manifest.get("credentials") or [])
    if not isinstance(raw_creds, list):
        errors.append("credentials 必须是数组或 A1 对象表")
    else:
        seen_keys: set[str] = set()
        for item in raw_creds:
            if not isinstance(item, dict):
                errors.append("credentials 条目缺少 key 或 name")
                continue
            key = _credential_identity(item)
            if not key:
                errors.append("credentials 条目缺少 key 或 name")
                continue
            if key in seen_keys:
                errors.append(f"credentials key 重复: {key}")
                continue
            seen_keys.add(key)
            credentials.append({
                "key": key,
                "label": _credential_label(item, key),
                "required": bool(item.get("required", False)),
            })

    bundled = []
    raw_bundled = manifest.get("bundled_skills") or []
    if not isinstance(raw_bundled, list):
        errors.append("bundled_skills 必须是数组")
    else:
        seen_skills: set[str] = set()
        for item in raw_bundled:
            if not isinstance(item, dict):
                errors.append("bundled_skills 条目缺少 skill_name 或 name")
                continue
            sn = _bundled_skill_identity(item)
            if not sn:
                errors.append("bundled_skills 条目缺少 skill_name 或 name")
                continue
            if sn in seen_skills:
                errors.append(f"bundled_skills skill_name 重复: {sn}")
                continue
            seen_skills.add(sn)
            bundled.append({
                "skill_name": sn,
                "display_name": str(item.get("display_name", "") or sn),
                "description": str(item.get("description", "") or ""),
                "agent_type": str(item.get("agent_type", "") or ""),
            })

    normalized = {
        "name": name,
        "version": version,
        "display_name": str(manifest.get("display_name", "") or name),
        "description": str(manifest.get("description", "") or ""),
        "author": str(manifest.get("author", "") or ""),
        "credentials": credentials,
        "bundled_skills": bundled,
    }
    return normalized, errors


def _invalidate_capability_cache() -> None:
    """安装/卸载/启停后清能力清单缓存（Issue #5509 Spec 技术要求 4）。

    worker 独立进程可能没有能力缓存模块（导入失败），失败不改变业务结果。
    """
    try:
        from src.domains.runtime.engine.plugin_state import invalidate_plugin_cache
        invalidate_plugin_cache()
    except ImportError:  # pragma: no cover - worker 独立进程无能力缓存
        log.warning("plugin capability cache unavailable in worker process")


def install_plugin(manifest: dict, source: str = "market",
                   create_skill_rows: bool = True,
                   scope: str = "org", owner_id: str = "") -> dict:
    """安装（注册）插件：upsert 行 + 重建 bundled_skills 映射。

    归属三档（Issue #5509）：唯一键 (name, scope, owner_id)。
    - org：存量/全局安装（owner_id 固定 ''）；
    - repo：owner_id=repo_key（本仓全员生效）；
    - user：owner_id=user_id（仅本人生效）。
    缺省 scope=org 保持既有调用方（无 context 的安装事实）兼容。

    挂点⑤联动：bundled_skills 中不存在的技能按 scope='official' 创建
    技能行（created_by_plugin=1，卸载时联动移除）；已存在的技能仅做
    来源映射（created_by_plugin=0，卸载只解除标注）。
    既有判定跨 scope（official/user/repo）：同名技能已存在于任意作用域
    时不再创建 official 重复行（避免技能市场同名冲突，QA c3）。
    """
    normalized, errors = parse_plugin_manifest(manifest)
    if errors:
        return {"ok": False, "errors": errors}
    scope, owner_id = normalize_scope_owner(scope, owner_id)
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_plugin_registry (id, name, scope, owner_id, version, display_name, description, author, "
            "credentials_json, bundled_skills_json, status, source, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(name, scope, owner_id) DO UPDATE SET version=excluded.version, "
            "display_name=excluded.display_name, description=excluded.description, "
            "author=excluded.author, credentials_json=excluded.credentials_json, "
            "bundled_skills_json=excluded.bundled_skills_json, status='installed', "
            "updated_at=excluded.updated_at",
            (uuid7_str(), normalized["name"], scope, owner_id,
             normalized["version"], normalized["display_name"],
             normalized["description"], normalized["author"],
             json.dumps(normalized["credentials"], ensure_ascii=False),
             json.dumps(normalized["bundled_skills"], ensure_ascii=False),
             "installed", source, now, now))
        c.execute("SELECT id FROM grape_t_plugin_registry WHERE name=? AND scope=? AND owner_id=?",
                  (normalized["name"], scope, owner_id))
        plugin_id = c.fetchone()[0]
        # 重建捆绑技能映射
        c.execute("DELETE FROM grape_t_plugin_skill WHERE plugin_id=?", (plugin_id,))
        for bs in normalized["bundled_skills"]:
            sn = bs["skill_name"]
            row = c.execute(
                "SELECT id FROM skill WHERE skill_name=? AND is_active=1 LIMIT 1",
                (sn,)).fetchone()
            created = 0
            if create_skill_rows and not row:
                c.execute(
                    "INSERT INTO skill (skill_name, display_name, description, agent_type, "
                    "scope, owner_id, is_active, like_count) VALUES (?,?,?,?,?,?,1,0)",
                    (sn, bs["display_name"],
                     bs["description"] or f"插件 {normalized['display_name']} 捆绑技能",
                     bs["agent_type"] or "auto", "official", ""))
                created = 1
            c.execute(
                "INSERT OR IGNORE INTO grape_t_plugin_skill (plugin_id, skill_name, created_by_plugin) "
                "VALUES (?,?,?)", (plugin_id, sn, created))
        db.commit()
    log.info(f"plugin installed: {normalized['name']} v{normalized['version']} "
             f"scope={scope} owner={owner_id or '-'}")
    _invalidate_capability_cache()
    _repo_key = owner_id if scope == "repo" else ""
    _user_id = owner_id if scope == "user" else ""
    return {"ok": True, "plugin": get_plugin(normalized["name"], _repo_key, _user_id)}


def _scene_referenced_skills(skill_names: list[str]) -> set[str]:
    """查询被 active 场景节点引用的技能名集合（卸载联动保护，QA c2）。

    场景引用权威存储：devops_pipeline_scene.nodes_json（node.skill）。
    表未就绪（旧库）等异常按无引用处理，不阻塞卸载主链路。
    """
    if not skill_names:
        return set()
    wanted = set(skill_names)
    referenced: set[str] = set()
    try:
        with db_lock:
            rows = db.cursor().execute(
                "SELECT nodes_json FROM devops_pipeline_scene WHERE is_active=1").fetchall()
        for (nodes_json,) in rows:
            try:
                nodes = json.loads(nodes_json or "[]")
            except Exception:
                continue
            if not isinstance(nodes, list):
                continue
            for n in nodes:
                if isinstance(n, dict) and (n.get("skill") or "") in wanted:
                    referenced.add(n["skill"])
    except Exception as e:
        log.warning(f"_scene_referenced_skills failed: {e}")
    return referenced


def uninstall_plugin(name: str, scope: str = "", owner_id: str = "") -> dict:
    """卸载插件：删安装行 + 映射；插件创建的技能行联动移除（挂点⑤）。

    Issue #5509 三档：scope/owner_id 均给出时只删该归属行；缺省时删除该名称
    的全部归属行（保持既有 DELETE /api/plugins/{name} 的按名卸载语义）。

    仅移除仍处于 created_by_plugin=1 且未被其他插件标注的技能行；
    既有技能（created_by_plugin=0）只解除来源标注。
    场景引用保护（QA c2）：被 active 场景节点（node.skill）引用的
    created 技能不硬删（保留技能行避免破坏在用场景），仅解除来源标注，
    并以 kept_skill_names 返回保留名单。
    """
    _scope = str(scope or "").strip()
    _owner = str(owner_id or "").strip()
    with db_lock:
        c = db.cursor()
        if _scope:
            rows = list(c.execute(
                "SELECT id FROM grape_t_plugin_registry WHERE name=? AND scope=? AND owner_id=?",
                (name, _scope, _owner)))
        else:
            rows = list(c.execute(
                "SELECT id FROM grape_t_plugin_registry WHERE name=?", (name,)))
        if not rows:
            return {"ok": False, "errors": [f"插件不存在: {name}"]}
        plugin_ids = [r[0] for r in rows]
        id_placeholders = ",".join("?" for _ in plugin_ids)
        c.execute(
            "SELECT DISTINCT ps.skill_name FROM grape_t_plugin_skill ps "
            f"WHERE ps.plugin_id IN ({id_placeholders}) AND ps.created_by_plugin=1 "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM grape_t_plugin_skill ps2 "
            "  WHERE ps2.skill_name=ps.skill_name AND ps2.plugin_id NOT IN ("
            f"    {id_placeholders}))",
            (*plugin_ids, *plugin_ids))
        created_skills = [r[0] for r in c]
    # 场景引用检查放锁外（只读扫描，避免长事务占写锁）
    protected = _scene_referenced_skills(created_skills)
    removable = [sn for sn in created_skills if sn not in protected]
    with db_lock:
        c = db.cursor()
        id_placeholders = ",".join("?" for _ in plugin_ids)
        for sn in removable:
            c.execute("DELETE FROM skill WHERE skill_name=? AND scope='official'", (sn,))
        c.execute(f"DELETE FROM grape_t_plugin_skill WHERE plugin_id IN ({id_placeholders})",
                  tuple(plugin_ids))
        c.execute(f"DELETE FROM grape_t_plugin_registry WHERE id IN ({id_placeholders})",
                  tuple(plugin_ids))
        db.commit()
    _invalidate_capability_cache()
    log.info(f"plugin uninstalled: {name} (rows={len(plugin_ids)}, "
             f"bundled skill rows removed: {len(removable)}, "
             f"kept for scene references: {sorted(protected)})")
    return {"ok": True, "removed_skill_names": removable,
            "kept_skill_names": sorted(protected)}


_PLUGIN_STATUSES = ("installed", "disabled")


def set_plugin_status(name: str, status: str, scope: str = "",
                      owner_id: str = "") -> dict:
    """启停插件（Issue #5490）：只改安装注册表 status，不删行、不卸载。

    Issue #5509：给出 scope/owner_id 时只改该归属行；缺省改该名称全部归属行。
    - `installed` ↔ `disabled` 可逆状态机；重复设置同值幂等（changed=False）；
    - 非法状态/插件不存在 → `{"ok": False, "errors": [...]}`；
    - 状态变化后清能力清单缓存，避免任务 prompt 仍注入已停用插件（下次下发生效）。
    """
    if status not in _PLUGIN_STATUSES:
        return {"ok": False, "errors": [f"非法插件状态: {status}（允许 installed/disabled）"]}
    if db is None:
        return {"ok": False, "errors": ["插件注册表不可用"]}
    now = datetime.now(timezone.utc).isoformat()
    _scope = str(scope or "").strip()
    _owner = str(owner_id or "").strip()
    with db_lock:
        c = db.cursor()
        if _scope:
            rows = list(c.execute(
                "SELECT id, status FROM grape_t_plugin_registry "
                "WHERE name=? AND scope=? AND owner_id=?",
                (name, _scope, _owner)))
        else:
            rows = list(c.execute(
                "SELECT id, status FROM grape_t_plugin_registry WHERE name=?",
                (name,)))
        if not rows:
            return {"ok": False, "errors": [f"插件不存在: {name}"]}
        changed_ids = [r[0] for r in rows if (r[1] or "installed") != status]
        if changed_ids:
            placeholders = ",".join("?" for _ in changed_ids)
            c.execute(
                f"UPDATE grape_t_plugin_registry SET status=?, updated_at=? "
                f"WHERE id IN ({placeholders})",
                (status, now, *changed_ids))
            db.commit()
    changed = bool(changed_ids)
    if changed:
        _invalidate_capability_cache()
        log.info(f"plugin status changed: {name} -> {status}")
    return {"ok": True, "name": name, "status": status, "changed": changed}


def sync_installed_version(name: str, market_scope: str, owner_id: str,
                           version: str) -> int:
    """市场版本族切换后回写安装注册表 version（Issue #5509 QA c3）。

    回滚/版本切换只改市场表 ``grape_t_plugin``，已装行仍指向旧版本 → 「我的插件」
    版本列与能力注入版本滞后。按市场归属映射到安装注册表三档后同步；无匹配
    安装行（未安装）时返回 0，不影响回滚结果。
    """
    reg_scope = INSTALL_SCOPE_BY_MARKET.get(str(market_scope or ""), "org")
    version = str(version or "").strip()
    if db is None or db_lock is None or not version:
        return 0
    _, owner = normalize_scope_owner(reg_scope, owner_id)
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        cur = db.cursor().execute(
            "UPDATE grape_t_plugin_registry SET version=?, updated_at=? "
            "WHERE name=? AND scope=? AND owner_id=?",
            (version, now, name, reg_scope, owner))
        db.commit()
        rowcount = cur.rowcount or 0
    if rowcount:
        _invalidate_capability_cache()
    return rowcount


def get_plugin(name: str, repo_key: str = "", user_id: str = "") -> dict | None:
    """按名称查可见插件（含解析后的 credentials / bundled_skills）。

    Issue #5509：按 context（当前仓 + 当前用户）过滤三档归属；同名多档时
    优先个人档 → 仓库档 → org 档，保证本人安装的覆盖项优先命中。
    """
    visible, params = _visibility_sql(repo_key, user_id)
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT id, name, version, display_name, description, author, "
            "credentials_json, bundled_skills_json, status, source, scope, owner_id "
            f"FROM grape_t_plugin_registry WHERE name=? AND {visible} "
            "ORDER BY CASE scope WHEN 'user' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END, "
            "updated_at DESC, id DESC LIMIT 1",
            (name, *params)).fetchone()
    if not row:
        return None
    return _row_to_plugin(row)


def list_plugins(repo_key: str = "", user_id: str = "") -> list[dict]:
    """列出 context 可见的已安装插件（org 全量 + repo 本仓 + user 本人）。"""
    visible, params = _visibility_sql(repo_key, user_id)
    with db_lock:
        c = db.cursor()
        rows = list(c.execute(
            "SELECT id, name, version, display_name, description, author, "
            "credentials_json, bundled_skills_json, status, source, scope, owner_id "
            f"FROM grape_t_plugin_registry WHERE {visible} "
            "ORDER BY created_at DESC, id DESC", tuple(params)))
    return [_row_to_plugin(r) for r in rows]


def _row_to_plugin(row) -> dict:
    try:
        credentials = json.loads(row[6]) if row[6] else []
    except Exception:
        credentials = []
    try:
        bundled = json.loads(row[7]) if row[7] else []
    except Exception:
        bundled = []
    return {
        "id": row[0], "name": row[1], "version": row[2], "display_name": row[3],
        "description": row[4] or "", "author": row[5] or "",
        "credentials": credentials, "bundled_skills": bundled,
        "status": row[8] or "installed", "source": row[9] or "market",
        "scope": row[10] or "org", "owner_id": row[11] or "",
    }


def plugin_skill_source_map() -> dict[str, str]:
    """skill_name → 插件 display_name 映射（技能市场"来自插件 X"标注）。

    来源 = 安装注册表 `grape_t_plugin_registry`（安装事实），不是市场表
    `grape_t_plugin`（#5431：市场表 status 枚举无 installed，误 JOIN 恒空）。
    """
    with db_lock:
        c = db.cursor()
        rows = c.execute(
            "SELECT ps.skill_name, p.display_name FROM grape_t_plugin_skill ps "
            "JOIN grape_t_plugin_registry p ON p.id=ps.plugin_id "
            "WHERE p.status='installed'").fetchall()
    return {r[0]: (r[1] or "") for r in rows}
