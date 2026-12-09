"""Issue #1245: 建单前场景可用性预校验（静态只读）。

目标：在创建 Issue 之前，对所选场景中「存在且 enabled」的节点做四检：
1) 绑定引擎在 agent_runtimes 存在；
2) 至少一台可用（沿用派发链路的在线/心跳判定 + 健康分阈值）；
3) 引擎归属合法（user 档属创建者本人，repo 档属当前仓库）；
4) 节点技能对创建者可解析（skill_id 有效或 resolve_skill_id 命中）。

另有结构校验（next 悬空 / 节点 id 重复）与三类豁免（空绑定=广播模式
（Issue #3396：SRE 特例已删）、enabled=false、skill 为空）。配置缺失/解析失败回落默认全开（不因缺配置跳过
校验），查询/探测异常逐一 fail-open，避免误拦正常建单。
"""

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
    """读取预校验开关。

    文件缺失/解析失败/字段异常一律回落默认全开（enforce=true + 全部 reason 开启），
    即「缺配置仍校验」，不因配置文件缺失静默跳过预校验。
    """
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
    """返回可用于 user 档归属比对的用户名集合与数字 uid 集合。

    生产数据形态：user 凭据的 runtime_credentials.owner_id 恒为 ''（用户名写在
    owner_name），用户引擎 agent_runtimes.owner_id 存 grape_accounts.id 数字串。
    因此这里同时产出「用户名」与「数字 uid」两套标识，双向按需解析。
    """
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
    """单次批量查询引擎存在性、归属与在线信息（1 次 DB 查询/节点）。"""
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
    """只读查询健康分（不触发 health_scorer 的现算落库，保持预校验零副作用）。"""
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
    """按派发链路同一把尺子判定可用：本机引擎隐藏判据 + status/心跳 + 健康分阈值（只读）。

    Issue #5294：开关开启（不识别本机引擎）时，本机直连行（``credential_id=0``）与派发池
    一样不参与可用性判定——否则同一场景预检通过、实际派发空池，预检结论与派发结果相反。
    过滤点复用 ``engine_select.hide_local_engine``（单一真源），不另立判据。
    """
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
    """configs/pipelines.json 引用的官方/平台技能名集合（Issue #5486 报错分层）。

    被随仓库发布的场景模板引用 = 平台负责交付；不在其中且物化失败 = 用户配置问题。
    文件缺失/解析失败返回空集合（分层降级为用户配置，不误判平台缺包）。
    """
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
    """技能物化失败归因：`platform`（平台未交付）或 `user`（用户配置/拼写）。"""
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
    """场景级技能就绪度（Issue #5486）：返回 {ready, missing:[{node,skill,reason}]}。

    判据与建单预检同源：`evaluate` scope 判定 + `_skill_resolvable`（resolve→物化门禁），
    不另写解析链。仅用于列表可见性（未就绪置灰），不新增阻断。
    """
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
            from src.domains.mgmt.public import get_skill_by_id  # 跨域走 owner public
            if get_skill_by_id(skill_id):
                return True
        except Exception as e:
            log.warning(f"scene_precheck: get_skill_by_id failed (fail-open): {e}")
            return True
    if not skill_name:
        return False
    try:
        from src.domains.mgmt.public import resolve_skill_id  # 跨域走 owner public
        # Issue #4040：场景节点按名解析只认 repo→official，与派发/门禁同口径。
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
    """返回首个归属非法引擎信息；合法/无法判定返回 None。"""
    from src.kernel.repo_key import from_repo_key
    current_repo = (from_repo_key(repo_key or "") or "").strip()
    names_lower = {n.lower() for n in names if n}
    uid_set = {u for u in uids if u}
    for row in rows:
        scope = row.get("scope") or ""
        owner = row.get("owner_id") or ""
        owner_name = row.get("owner_name") or ""
        if scope == "user":
            candidates = [c for c in (owner, owner_name) if c]
            if not candidates:
                # 归属字段全空 → 无法判定，fail-open
                continue
            if any(c.lower() in names_lower or c in uid_set for c in candidates):
                continue
            return {"engine_id": row["runtime_id"], "reason": "user",
                    "owner": owner or owner_name}
        elif scope == "repo":
            owner_norm = (from_repo_key(owner) or "").strip()
            if owner_norm and current_repo and owner_norm != current_repo:
                return {"engine_id": row["runtime_id"], "reason": "repo", "owner": owner_norm}
    return None

def _append_problem(problems: list, cfg: dict, reason_code: str, node_tag: str,
                    engine_ids=None, message: str = "", suggestion: str = "",
                    detail: dict | None = None) -> None:
    if not cfg["reasons"].get(reason_code, True):
        return
    item = {
        "node_tag": node_tag or "",
        "engine_ids": list(engine_ids or []),
        "reason_code": reason_code,
        "message": message,
        "suggestion": suggestion,
    }
    # Issue #5208：建单拒绝错误体按候选引擎逐条透出判定明细与阈值（可选附加字段，
    # 不改变既有消费方对 reason_code/message 的读取）。
    if detail:
        item["candidates"] = detail.get("candidates") or []
        item["thresholds"] = detail.get("thresholds") or {}
        item["threshold_source"] = detail.get("threshold_source") or ""
        item["candidate_reason_codes"] = detail.get("reason_codes") or []
    problems.append(item)

def summarize_problems(problems: list, limit: int = 3) -> str:
    """把 problems 压成一行摘要（API / webhook 共用，避免重复实现）。"""
    return "；".join(
        str(p.get("message") or p.get("reason_code") or "")
        for p in (problems or [])[:limit])

def problem_reason_codes(problems: list) -> list[str]:
    """按出现顺序去重 reason_code（API / webhook 共用）。"""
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
# Issue #5294：开关开启时「全部离线」文案会把「本机行被开关隐藏」误报成机器掉线，
        # 用户按提示去启机器/选本机仍是同一个空池——只绑本机行时点明开关与替代路径。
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
            # Issue #5486：报错分层——平台内置技能包未交付 vs 用户配置问题。
            # 平台缺包时用户无自救手段，必须给出「改用普通流水线」替代路径，
            # 不能把平台交付缺口描述成用户拼写/上传问题。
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
    _cand = list(result.get("rebind_candidates") or [])
    if _cand:
        _suggestion = ("repo 级场景不可引用 user 级技能，"
                       f"{format_rebind_hint(_cand)}")
    _append_problem(
        problems, cfg, "skill_unresolvable", tag, [],
        message=f"节点 {tag} 的技能不可解析：{skill_name or skill_id}"
                f"（{result.get('reason') or 'skill scope 不匹配'}）",
        suggestion=_suggestion)

def _resolve_engine_refs(n: dict) -> list[int]:
    """节点引擎引用解析（uid 优先、id 回落）——与调度层 get_scene_pool_engine_ids
    同一判据（#646/#868 uid 改造口径 + #1208 三模式）。

    - engine_runtime_uids 非空 → 按 agent_runtimes.engine_uid 解析为引擎 id 列表
      （uid 悬空/查不到 → 0 哨兵，交由 _check_engine_binding 的存在性校验报
      「绑定的引擎不存在」，不静默放行）；
    - uids 为空 → 回落 engine_runtime_ids（legacy 轨，行为不变）。

    注意 selector 模式节点两轨均空是**合法**（按标签圈池）；Issue #3396 起
    SRE 空绑定同款按广播模式放行（禁广播特例已删）。
    """
    _uids = [u for u in (n.get("engine_runtime_uids") or []) if str(u or "").strip()]
    if _uids:
        from src.domains.runtime import public as _rt_pcheck
        try:
            # owner 域公开读原语（任意拓扑；lib 模式走注册面）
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
    """标准解析未命中时补查用户个人场景（Issue #979 / #1245）。"""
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
    """建单前场景可用性预校验。

    返回 {"ok", "problems", "warnings", "trace_id"}；problems 非空即 ok=False。
    配置 enforce=false、场景不存在、查询异常一律放行（fail-open）。
    标准解析未命中时会补查 user 个人场景（scene_market scope='user'）。

    explicit=False 表示场景不是用户显式选的（建单选智能推荐/留空时由仓库
    dev_scene 或内置 default 兜底）：这种场景的节点问题用户无从修复，
    转为 warnings 放行，不拦建单（否则 default 模板自带的 sre 节点会把
    所有走智能推荐的仓库全部拦死）。

    skip_terminal_sre=True 仅用于组织下派：末尾 SRE/部署节点默认由组织级
    部署流程负责，此时该节点的引擎/技能问题不阻断建单；其它节点问题照旧。
    """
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
        # fail-open：预校验自身的异常不得误拦正常建单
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
