
import json

import os

import uuid

from src.kernel.config import CONFIG_DIR, log

REASON_CODES = (
    "engine_missing",
    "engine_all_offline",
    "foreign_personal_engine",
    "skill_unresolvable",
    "scene_node_dangling",
    "scene_node_duplicate",
    "org_scene_requires_org_repo",
)

_PREHECK_CONFIG_PATH = os.path.join(CONFIG_DIR, "scene-precheck.json")

_TERMINAL_NEXT = {"done", "complete", "end"}

_HEALTH_THRESHOLD = 30

def _default_config() -> dict:
    return {"enforce": True, "reasons": {code: True for code in REASON_CODES},
            "fail_open": False}

def load_precheck_config() -> dict:
    cfg = _default_config()
    try:
        with open(_PREHECK_CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("config root is not an object")
        if "enforce" in raw:
            cfg["enforce"] = bool(raw.get("enforce"))
        reasons = raw.get("reasons") or {}
        if not isinstance(reasons, dict):
            reasons = {}
        for code in REASON_CODES:
            if code in reasons:
                cfg["reasons"][code] = bool(reasons.get(code))
    except FileNotFoundError:
        log.warning("scene_precheck: config missing, use default (all reasons enabled)")
    except Exception as e:
        log.warning(f"scene_precheck: config load failed, use default (all reasons enabled): {e}")
    return cfg

def _normalize_engine_ids(raw) -> list[int]:
    out = []
    for item in raw or []:
        try:
            rid = int(item)
        except (TypeError, ValueError):
            continue
        if rid and rid not in out:
            out.append(rid)
    return out

def _node_key(node: dict) -> str:
    return str(node.get("id") or node.get("tag") or "").strip()

def _node_skill_id(node: dict) -> int:
    try:
        return int(node.get("skill_id") or 0)
    except (TypeError, ValueError):
        return 0

def _user_identities(user) -> tuple[set[str], set[str]]:
    user = user or {}
    names: set[str] = set()
    uids: set[str] = set()
    for key in ("username", "external_login", "login", "name"):
        val = str(user.get(key) or "").strip()
        if val:
            names.add(val)
    uid = str(user.get("id") or "").strip()
    if uid.isdigit() and int(uid) > 0:
        uids.add(uid)
    try:
        from src.domains.mgmt.public import (
            get_grape_account_by_id,
            get_grape_account_by_username,
        )
        for _uid in list(uids):
            try:
                acc = get_grape_account_by_id(int(_uid))
                if acc and acc.get("username"):
                    names.add(str(acc["username"]).strip())
            except Exception as e:
                log.warning(f"scene_precheck: resolve uid->username failed ({_uid}): {e}")
        for _name in list(names):
            try:
                acc = get_grape_account_by_username(_name)
                if acc and acc.get("id"):
                    uids.add(str(acc["id"]).strip())
            except Exception as e:
                log.warning(f"scene_precheck: resolve username->uid failed ({_name}): {e}")
    except Exception as e:
        log.warning(f"scene_precheck: identity resolution unavailable: {e}")
    names.discard("")
    uids.discard("")
    return names, uids

def _lookup_engine_rows(engine_ids: list[int]) -> dict[int, dict]:
    if not engine_ids:
        return {}
    from src.kernel.domain_db import cursor
    placeholders = ",".join("?" * len(engine_ids))
    with cursor("runtime") as c:
        c.execute(
            "SELECT r.id, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
            "COALESCE(rc.scope, r.scope, ''), "
            "COALESCE(NULLIF(rc.owner_id, ''), r.owner_id, ''), "
            "COALESCE(rc.owner_name, '') "
            "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
            f"WHERE r.id IN ({placeholders})",
            tuple(engine_ids))
        rows = c.fetchall()
    out = {}
    for r in rows:
        out[int(r[0])] = {
            "runtime_id": int(r[0]),
            "status": r[1] or "",
            "healthy": bool(r[2]),
            "installed": bool(r[3]),
            "credential_id": r[4] or 0,
            "last_seen_at": r[5] or "",
            "scope": (r[6] or "").strip().lower(),
            "owner_id": str(r[7] or "").strip(),
            "owner_name": str(r[8] or "").strip(),
        }
    return out

def _read_health_scores(runtime_ids: list[int]) -> dict[int, int]:
    if not runtime_ids:
        return {}
    from src.kernel.domain_db import cursor
    placeholders = ",".join("?" * len(runtime_ids))
    with cursor("runtime") as c:
        c.execute(
            "SELECT runtime_id, health_score FROM runtime_health_scores "
            f"WHERE runtime_id IN ({placeholders})",
            tuple(runtime_ids))
        return {int(r[0]): int(r[1] or 0) for r in c.fetchall()}

def _available_engines(rows: list[dict]) -> list[dict]:
    if not rows:
        return []
    from src.domains.runtime.engine.engine_select import _health_ok, hide_local_engine
    rows = [r for r in rows if not hide_local_engine(r)]
    if not rows:
        return []
    healthy = [r for r in rows if _health_ok(r)]
    if not healthy:
        return []
    try:
        try:
            from src.domains.runtime.engine.health_scorer import _HEALTH_THRESHOLD as _score_threshold
        except Exception:
            _score_threshold = _HEALTH_THRESHOLD
        scores = _read_health_scores([r["runtime_id"] for r in healthy])
        return [r for r in healthy
                if scores.get(r["runtime_id"], 100) >= _score_threshold]
    except Exception as e:
        # 健康分查询异常 → 只按在线/心跳判定（fail-open，宁可放行不误拦）
        log.warning(f"scene_precheck: health score lookup failed, degrade to online check: {e}")
        return healthy

def _pipeline_skill_names() -> set[str]:
    names: set[str] = set()
    try:
        with open(os.path.join(CONFIG_DIR, "pipelines.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
        for scene in (data.get("scenes") or {}).values():
            for node in (scene or {}).get("nodes") or []:
                skill = str((node or {}).get("skill") or "").strip()
                if skill:
                    names.add(skill)
    except Exception as e:
        log.warning(f"scene_precheck: pipelines.json skill set unavailable: {e}")
    return names


def _skill_failure_layer(skill_name: str) -> str:
    skill_name = (skill_name or "").strip()
    if not skill_name:
        return "user"
    try:
        _cfg = os.path.join(CONFIG_DIR, "skill-description.json")
        if os.path.isfile(_cfg):
            with open(_cfg, "r", encoding="utf-8") as f:
                _data = json.load(f)
            if isinstance(_data, dict) and skill_name in _data:
                return "platform"
    except Exception as e:
        log.warning(f"scene_precheck: skill-description read failed: {e}")
    return "platform" if skill_name in _pipeline_skill_names() else "user"


def scene_skill_readiness(nodes: list, repo_key: str, user_id: str = "") -> dict:
    from src.api.scene_skill_scope import evaluate
    missing: list[dict] = []
    for n in nodes or []:
        if not isinstance(n, dict) or n.get("enabled") is False:
            continue
        skill_name = str(n.get("skill") or "").strip()
        skill_id = _node_skill_id(n)
        if not (skill_name or skill_id):
            continue
        tag = _node_key(n)
        result = evaluate(n, repo_key, "repo")
        if not result.get("ok"):
            missing.append({
                "node": tag,
                "skill": skill_name or str(skill_id),
                "reason": result.get("reason") or "skill scope 不匹配",
                "reason_code": "skill_unresolvable",
                "layer": "user",
            })
            continue
        if result.get("source") == "unresolved" and not _skill_resolvable(
                n, repo_key, user_id or ""):
            _reason = f"skill '{skill_name}' 不可物化（skill 表无行且官方内置包缺失）"
            try:
                from src.domains.runtime.engine.service import verify_skill_materializable
                _ok, _detail, _sid = verify_skill_materializable(
                    skill_name, skill_id=skill_id, repo_key=repo_key,
                    user_id=user_id or "", allow_user=False)
                if _detail:
                    _reason = _detail
            except Exception as e:
                log.warning(f"scene_precheck: readiness verify failed (fail-open): {e}")
            missing.append({
                "node": tag,
                "skill": skill_name,
                "reason": _reason,
                "reason_code": "skill_unresolvable",
                "layer": _skill_failure_layer(skill_name),
            })
    return {"ready": not missing, "missing": missing}


def _skill_resolvable(node: dict, repo_key: str, user_id: str) -> bool:
    skill_name = str(node.get("skill") or "").strip()
    skill_id = _node_skill_id(node)
    if skill_id:
        try:
            from src.domains.mgmt.public import get_skill_by_id
            if get_skill_by_id(skill_id):
                return True
        except Exception as e:
            log.warning(f"scene_precheck: get_skill_by_id failed (fail-open): {e}")
            return True
    if not skill_name:
        return False
    try:
        # Issue #4040：场景节点按名解析只认 repo→official，与派发/门禁同口径。
        from src.domains.mgmt.public import resolve_skill_id
        if resolve_skill_id(skill_name, repo_key=repo_key, user_id=user_id or "",
                            allow_user=False):
            return True
    except Exception as e:
        log.warning(f"scene_precheck: resolve_skill_id failed (fail-open): {e}")
        return True
    # Issue #2118：skill 表无行（如 org-* 组织技能 sid=0）时复用派发链路同一
    # 物化门禁 verify_skill_materializable——官方内置包可解析即放行，避免真实
    # 建单前误报 skill_unresolvable；确实不可物化则保持拦截。
    try:
        from src.domains.runtime.engine.service import verify_skill_materializable
        ok, _reason, _sid = verify_skill_materializable(
            skill_name, skill_id=skill_id, repo_key=repo_key, user_id=user_id or "",
            allow_user=False)
        return bool(ok)
    except Exception as e:
        log.warning(f"scene_precheck: verify_skill_materializable failed (fail-open): {e}")
        return True

def _ownership_problem(rows: list[dict], repo_key: str,
                       names: set[str], uids: set[str]) -> dict | None:
    from src.kernel.db_errors import DB_ERRORS
    from src.kernel.repo_key import from_repo_key
    current_repo = (from_repo_key(repo_key or "") or "").strip().lower()
    names_lower = {n.lower() for n in names if n}
    uid_set = {u for u in uids if u}
    # Issue #5237：repo 档归属 = 凭据绑定集合 ∪ 主仓库，判据归一在
    # runtime.public.credential_repo_set（与保存/派发/探测同一事实源）；
    # 按凭据缓存，同一凭据的多个引擎只读一次。
    _repo_sets: dict[int, set] = {}
    for row in rows:
        scope = row.get("scope") or ""
        owner = row.get("owner_id") or ""
        owner_name = row.get("owner_name") or ""
        if scope == "user":
            candidates = [c for c in (owner, owner_name) if c]
            if not candidates:
                continue
            if any(c.lower() in names_lower or c in uid_set for c in candidates):
                continue
            return {"engine_id": row["runtime_id"], "reason": "user",
                    "owner": owner or owner_name}
        elif scope == "repo":
            _cred_id = int(row.get("credential_id") or 0)
            _own = _repo_sets.get(_cred_id)
            if _own is None:
                try:
                    from src.domains.runtime.public import credential_repo_set as _crs
                    _own = _crs(_cred_id) if _cred_id else set()
                except DB_ERRORS as _e:
                    # 绑定表读故障 → 退回主仓库单值（fail-closed 误拒面不变），错误级留痕。
                    log.error(f"scene_precheck: repo set resolve failed cred={_cred_id}: {_e}")
                    _own = set()
                _owner_norm = (from_repo_key(owner) or "").strip().lower()
                if _owner_norm:
                    _own.add(_owner_norm)
                if _cred_id:
                    _repo_sets[_cred_id] = _own
            if _own and current_repo and current_repo not in _own:
                return {"engine_id": row["runtime_id"], "reason": "repo",
                        "owner": ", ".join(sorted(_own))}
    return None

def _append_problem(problems: list, cfg: dict, reason_code: str, node_tag: str,
                    engine_ids=None, message: str = "", suggestion: str = "",
                    detail: dict | None = None, root_cause: str = "",
                    repair_paths: list | None = None) -> None:
    if not cfg["reasons"].get(reason_code, True):
        return
    item = {
        "node_tag": node_tag or "",
        "engine_ids": list(engine_ids or []),
        "reason_code": reason_code,
        "message": message,
        "suggestion": suggestion,
    }
    # Issue #6499：技能不可解析再细分根因（scope_mismatch 与其它环境/配置失败可区分），
    # 并透出至少一条可执行修复路径；不影响既有 reason_code 消费方。
    if root_cause:
        item["root_cause"] = root_cause
    if repair_paths:
        item["repair_paths"] = list(repair_paths)
    # Issue #5208：建单拒绝错误体按候选引擎逐条透出判定明细与阈值（可选附加字段，
    # 不改变既有消费方对 reason_code/message 的读取）。
    if detail:
        item["candidates"] = detail.get("candidates") or []
        item["thresholds"] = detail.get("thresholds") or {}
        item["threshold_source"] = detail.get("threshold_source") or ""
        item["candidate_reason_codes"] = detail.get("reason_codes") or []
    problems.append(item)

def summarize_problems(problems: list, limit: int = 3) -> str:
    return "；".join(
        str(p.get("message") or p.get("reason_code") or "")
        for p in (problems or [])[:limit])

def problem_reason_codes(problems: list) -> list[str]:
    codes = []
    for p in problems or []:
        code = p.get("reason_code") or ""
        if code and code not in codes:
            codes.append(code)
    return codes

def _check_structure(nodes: list, cfg: dict, problems: list) -> None:
    targets = set()
    for n in nodes:
        if not isinstance(n, dict):
            continue
        for key in ("id", "tag"):
            val = str(n.get(key) or "").strip()
            if val:
                targets.add(val)

    seen: set[str] = set()
    for n in nodes:
        if not isinstance(n, dict):
            continue
        key = _node_key(n)
        if not key:
            continue
        if key in seen:
            _append_problem(
                problems, cfg, "scene_node_duplicate", key,
                message=f"场景节点 id 重复：{key}",
                suggestion="删除或重命名重复节点后再建单")
        seen.add(key)

    for n in nodes:
        if not isinstance(n, dict):
            continue
        key = _node_key(n)
        nxt = str(n.get("next") or "").strip()
        if not nxt or nxt.lower() in _TERMINAL_NEXT:
            continue
        if nxt not in targets:
            _append_problem(
                problems, cfg, "scene_node_dangling", key,
                message=f"节点 {key} 的 next 指向不存在节点：{nxt}",
                suggestion="修正节点流向或删除悬空引用后再建单")

def _check_engine_binding(tag: str, eids: list[int], scene_id: str,
                          repo_key: str, names: set[str], uids: set[str],
                          cfg: dict, problems: list) -> None:
    # Issue #3396：删除 SRE「未绑定机器」预检特例——SRE 空绑定 = 广播模式
    # （与其他角色同口径，池内勾了 sre/all 的引擎可认领），不再是建单阻断项。
    if not eids:
        return

    rows_map = _lookup_engine_rows(eids)
    existing = [rows_map[eid] for eid in eids if eid in rows_map]
    missing = [eid for eid in eids if eid not in rows_map]
    if missing:
        # 逐台校验：部分缺失也不能静默放行
        _append_problem(
            problems, cfg, "engine_missing", tag, missing,
            message=f"节点 {tag} 绑定的引擎不存在（已删除/注销）：{missing}",
            suggestion="在场景配置中重新选择可用引擎后重试")
        log.warning(f"scene_precheck: scene={scene_id} node={tag} bound engines missing: {missing}")

    if not existing:
        return

    ownership = _ownership_problem(existing, repo_key, names, uids)
    if ownership:
        _append_problem(
            problems, cfg, "foreign_personal_engine", tag,
            [ownership["engine_id"]],
            message=f"节点 {tag} 的引擎 {ownership['engine_id']} 归属非法"
                    f"（{ownership['reason']} 档，owner={ownership['owner']}）",
            suggestion="仅可选择本人个人机器或当前仓库机器")

    available = _available_engines(existing)
    if not available:
        from src.domains.runtime.engine.engine_select import (
            disable_recognize_local_engine, is_local_direct_member)
        _ids = [r["runtime_id"] for r in existing]
        if disable_recognize_local_engine() and all(is_local_direct_member(r) for r in existing):
            _append_problem(
                problems, cfg, "engine_all_offline", tag, _ids,
                message=f"节点 {tag} 仅绑定了本机直连引擎，而本机引擎识别已关闭"
                        f"（disable_recognize_local_engine）：{_ids}",
                suggestion="为该场景绑定 worker 引擎，或关闭 disable_recognize_local_engine 后重试")
        else:
            # Issue #5208：拒绝体逐引擎给 heartbeat/health_score/阈值/失败率/命中规则，
            # 心跳正常而被健康分/失败率拒绝时不再笼统报「全部离线」。
            detail = None
            try:
                from src.domains.runtime.engine.dispatch_decision import (
                    build_dispatch_failure_detail, format_dispatch_failure_reason)
                detail = build_dispatch_failure_detail(
                    [r["runtime_id"] for r in existing], scene_id=scene_id, agent_type=tag)
                _message = (f"节点 {tag} 绑定的引擎全部离线或健康分不足：{_ids}；"
                            f"{format_dispatch_failure_reason(detail)}")
            except Exception as _de:
                log.warning(f"scene_precheck: dispatch detail build failed node={tag}: {_de}")
                _message = (f"节点 {tag} 绑定的引擎全部离线或健康分不足：{_ids}")
            _append_problem(
                problems, cfg, "engine_all_offline", tag, _ids,
                message=_message,
                suggestion="启动引擎或重新选择在线机器后重试", detail=detail)

def _check_skill(node: dict, tag: str, repo_key: str,
                 cfg: dict, problems: list, user_id: str = "") -> None:
    from src.api.scene_skill_scope import evaluate, format_rebind_hint
    skill_name = str(node.get("skill") or "").strip()
    skill_id = _node_skill_id(node)
    if not (skill_name or skill_id):
        return
    result = evaluate(node, repo_key, "repo", operator_id=user_id or "")
    if result["ok"]:
        # Issue #2118 复审：scope 门禁对「不在 skill 表」的形态 fail-open（官方内置包
        # 存量兼容），但建单前仍复用派发链路的物化门禁——确实不可物化的 ghost skill
        # 必须在这里拦住，否则会建出永远跑不起来的死单。
        if result.get("source") == "unresolved" and not _skill_resolvable(
                node, repo_key, user_id):
            if _skill_failure_layer(skill_name) == "platform":
                message = (f"节点 {tag} 的技能未交付：{skill_name or skill_id}"
                           "（平台内置技能包缺失，不是你的配置问题）")
                suggestion = ("该技能尚未随发布交付，请联系平台维护者；"
                              "如需继续建单，请改用当前仓库可用的普通流水线场景")
            else:
                message = (f"节点 {tag} 的技能不可解析：{skill_name or skill_id}"
                           "（skill 表无行且本地/官方技能包均不可物化）")
                suggestion = "重新选择技能、上传技能包，或确认技能名称拼写"
            _append_problem(
                problems, cfg, "skill_unresolvable", tag, [],
                message=message, suggestion=suggestion)
        return
    _suggestion = "重新选择技能或确认技能对当前用户/仓库可见"
    _root_cause = ""
    _repair = []
    try:
        from src.api.scene_skill_scope import failure_root_cause, repair_paths
        _root_cause = failure_root_cause(result)
        _repair = repair_paths(result)
    except Exception as e:
        log.warning(f"scene_precheck: skill root cause build failed (fail-open): {e}")
    _cand = list(result.get("rebind_candidates") or [])
    if _cand:
        _suggestion = ("repo 级场景不可引用 user 级技能，"
                       f"{format_rebind_hint(_cand)}")
    _append_problem(
        problems, cfg, "skill_unresolvable", tag, [],
        message=f"节点 {tag} 的技能不可解析：{skill_name or skill_id}"
                f"（{result.get('reason') or 'skill scope 不匹配'}）",
        suggestion=_suggestion, root_cause=_root_cause, repair_paths=_repair)

def _resolve_engine_refs(n: dict) -> list[int]:
    _uids = [u for u in (n.get("engine_runtime_uids") or []) if str(u or "").strip()]
    if _uids:
        from src.domains.runtime import public as _rt_pcheck
        try:
            return _rt_pcheck.runtime_ids_by_engine_uids(_uids)
        except Exception:
            return [0 for _u in _uids]
    return _normalize_engine_ids(n.get("engine_runtime_ids"))


def _check_nodes(nodes: list, scene_id: str, repo_key: str, user,
                 cfg: dict, problems: list) -> None:
    names, uids = _user_identities(user)
    user_id = next(iter(sorted(uids)), "")
    for n in nodes:
        if not isinstance(n, dict):
            continue
        if n.get("enabled") is False:
            continue
        tag = _node_key(n)
        # [uid 优先回落 2026-11-13] 引擎引用 uid 轨优先（#646/#868 口径），空再回落 id 轨
        eids = _resolve_engine_refs(n)
        _check_engine_binding(tag, eids, scene_id, repo_key, names, uids,
                              cfg, problems)
        _check_skill(n, tag, repo_key, cfg, problems, user_id)

def _scene_unresolved(scene: dict | None, scene_id: str) -> bool:
    return (not scene or scene.get("fallback")
            or bool(scene.get("scene_id") and scene.get("scene_id") != scene_id))

def _load_user_scene_nodes(scene_id: str, uids: set[str]):
    from src.api.pipeline_config import _query_user_market_scene_nodes
    for uid in sorted(uids):
        try:
            numeric_uid = int(uid)
        except (TypeError, ValueError):
            continue
        try:
            nodes = _query_user_market_scene_nodes(scene_id, numeric_uid)
        except Exception as e:
            log.warning(f"scene_precheck: user scene lookup failed (scene={scene_id}, uid={uid}): {e}")
            continue
        if nodes is not None:
            return nodes
    return None

def precheck_scene(scene_id: str, repo_key: str, user=None, explicit: bool = True,
                   skip_terminal_sre: bool = False) -> dict:
    trace_id = "pc_" + uuid.uuid4().hex[:16]
    out = {"ok": True, "problems": [], "warnings": [], "trace_id": trace_id}
    cfg = load_precheck_config()
    if cfg.get("fail_open"):
        out["warnings"].append("scene_precheck config failed, fail-open")
        return out
    if not cfg.get("enforce", True):
        out["warnings"].append("scene_precheck disabled by config")
        return out
    if not scene_id:
        out["warnings"].append("no scene selected, skip precheck")
        return out
    try:
        from src.api.pipeline_config import get_pipeline_config
        # 预校验判断的是「此刻能不能执行」：必须读真实配置，不能命中 60s 进程缓存
        # （双主各自持有缓存，另一台删/改场景后本机仍会用幽灵节点判定并发拦单）。
        scene = get_pipeline_config(scene_id, repo_key=repo_key, use_cache=False)
        if _scene_unresolved(scene, scene_id):
            _names, uids = _user_identities(user)
            personal_nodes = _load_user_scene_nodes(scene_id, uids) if uids else None
            if personal_nodes is not None:
                scene = {"scene_id": scene_id, "nodes": personal_nodes}
        if _scene_unresolved(scene, scene_id):
            # Issue #2118 复审：显式场景指向组织专用模板、而当前仓库非组织仓库时，
            # 不能按「场景未解析」warning fail-open（随后仍会建单 → 死单）。这里
            # fail-closed 明确阻断，避免普通仓库产出不可执行的组织场景任务。
            problems = out["problems"]
            try:
                from src.api.pipeline_config import scene_is_org_scoped, _repo_is_org_repo
                if scene_is_org_scoped(scene_id) and not _repo_is_org_repo(repo_key):
                    _append_problem(
                        problems, cfg, "org_scene_requires_org_repo", scene_id,
                        message=f"场景 {scene_id} 是组织专用场景，当前仓库不是组织仓库，无法执行",
                        suggestion="请在组织仓库中创建组织需求，或改用当前仓库可用的普通场景")
                    out["ok"] = False
                    return out
            except Exception as e:
                log.warning(f"scene_precheck: org-scope gate failed (fail-open): {e}")
            out["warnings"].append(f"scene not found: {scene_id}")
            return out
        nodes = scene.get("nodes") or []
        if not isinstance(nodes, list):
            out["warnings"].append("scene nodes is not a list, skip precheck")
            return out

        problems = out["problems"]
        _check_structure(nodes, cfg, problems)
        _check_nodes(nodes, scene_id, repo_key, user, cfg, problems)
        if skip_terminal_sre and nodes:
            last = nodes[-1] if isinstance(nodes[-1], dict) else {}
            _tokens = " ".join(str(last.get(k) or "").lower()
                               for k in ("id", "tag", "skill", "name"))
            if "sre" in _tokens or "deploy" in _tokens:
                _sre_keys = {str(last.get("id") or "").strip(),
                             str(last.get("tag") or "").strip(), "sre"}
                _sre_keys.discard("")
                problems[:] = [
                    p for p in problems
                    if str(p.get("node_tag") or "") not in _sre_keys
                ]
                try:
                    from src.kernel import org_metrics
                    org_metrics.observe_sre_skip("precheck", "allowed")
                except Exception:
                    pass
        if problems and not explicit:
            # 非用户显式选择的场景：问题降级为告警放行（用户没有可操作的修复入口）
            out["warnings"].extend(
                str(p.get("message") or p.get("reason_code") or "") for p in problems)
            log.warning(
                f"scene_precheck: non-explicit scene={scene_id} repo={repo_key} has "
                f"{len(problems)} problem(s), downgraded to warnings: {summarize_problems(problems)}")
            out["problems"] = []
            problems = out["problems"]
        out["ok"] = not problems
    except Exception as e:
        log.warning(f"scene_precheck: precheck failed, fail-open (scene={scene_id}): {e}")
        out["warnings"].append(f"precheck failed, fail-open: {e}")
        out["ok"] = True
        out["problems"] = []
    return out

"""Issue #1245: 建单前场景可用性预校验（静态只读）。

目标：在创建 Issue 之前，对所选场景中「存在且 enabled」的节点做四检：
1) 绑定引擎在 agent_runtimes 存在；
2) 至少一台可用（沿用派发链路的在线/心跳判定 + 健康分阈值）；
3) 引擎归属合法（user 档属创建者本人，repo 档属当前仓库）；
4) 节点技能与 repo 级场景 scope 兼容（Issue #1758 统一委托
   `scene_skill_scope.evaluate`；显式有效 `skill_id` 的 user 技能放行，见
   Issue #4041；按名引用的 user 技能 owner 对当前操作者/仓库属主可用时放行，
   见 Issue #5187）。

另有结构校验（next 悬空 / 节点 id 重复）与三类豁免（非 SRE 空绑定、
enabled=false、skill 为空）。配置缺失/解析失败回落默认全开（不因缺配置跳过
校验）；引擎查询/探测异常仍 fail-open，技能 scope 查询异常按单一判官
fail-closed，避免与保存/派发结论漂移。
"""
