from __future__ import annotations

import os
import re

ORIGIN_EXPLICIT = "explicit"
ORIGIN_CONTEXT_NAMED = "context_named"
ORIGIN_BOUND = "bound"

# 交办正文只承载业务描述（这一单要改/要看哪个技能、变更卡点名的目标技能、引用的
# 文档路径），把它当下一棒的技能来源等于让自由文本决定绑定：正文提到谁就绑谁，
# 而下一棒真正该跑什么由场景节点决定。Issue #6233 引入的正文点名在真实链路里只
# 命中过自身验收，其余命中都是「变更卡点了别的技能」这类误读，随后落成
# 节点名 + 别的技能 id 的错档任务（Issue #887 门禁拒执行）。因此默认关闭正文点名，
# 指定技能一律走 payload.skill / payload.skill_id（origin=explicit，由 #6820 校验错档）。
CONTEXT_NAMED_ENV = "GRAPE_A2A_CONTEXT_NAMED_SKILL"
_TRUTHY = ("1", "true", "yes", "on", "y")


def context_named_enabled() -> bool:
    """正文点名技能是否生效（默认关闭，仅在复盘旧行为时打开）。"""
    return str(os.environ.get(CONTEXT_NAMED_ENV, "") or "").strip().lower() in _TRUTHY

_SKILL_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{2,}")
_NAMED_MARKER_RE = re.compile(
    r"(?:目标技能|下游技能|使用技能|target_skill|skill_id|skill)"
    r"\s*[:：=]?\s*([A-Za-z][A-Za-z0-9_.-]{1,})",
    re.IGNORECASE)
_DIRECTIVE_WORDS = (
    "接办", "接手", "处理", "执行", "审查", "负责", "开发",
    "handle", "take", "review",
)
_STOPWORDS = frozenset({
    "issue", "pr", "the", "and", "for", "with", "from", "this", "that",
    "skill", "skills", "context", "agent", "coding", "review", "ready",
})


def _norm(value) -> str:
    return str(value or "").strip()


def _mismatch_policy_allows_user() -> bool:
    """Issue #6499：scope 不匹配经平台 owner 显式降级后才允许显式引用 user 技能。"""
    try:
        from src.api.scene_skill_scope import scope_mismatch_policy
        return scope_mismatch_policy() in ("warn", "allow")
    except Exception:
        return False


def _explicit_user_id(payload) -> str:
    """随单显式 owner id（user 档技能 owner 授权依据），缺省空串。"""
    payload = payload if isinstance(payload, dict) else {}
    for key in ("user_id", "target_user_id"):
        val = _norm(payload.get(key))
        if val:
            return val
    return ""


def parse_explicit_skill(payload) -> tuple[str, int]:
    payload = payload if isinstance(payload, dict) else {}
    skill_id = 0
    for key in ("skill_id", "target_skill_id"):
        try:
            _sid = int(payload.get(key) or 0)
        except (TypeError, ValueError):
            _sid = 0
        if _sid:
            skill_id = _sid
            break
    name = ""
    for key in ("skill", "skill_name", "target_skill"):
        _v = payload.get(key)
        if isinstance(_v, str) and _v.strip():
            name = _v.strip()
            break
    return name, skill_id


def _active_names(candidates: list[str], repo_key: str) -> set[str]:
    names = [n for n in candidates if n]
    if not names:
        return set()
    try:
        from src.domains.runtime.public import skill_names_active_scoped
        return set(skill_names_active_scoped(names, scopes=("repo", "official")))
    except Exception:
        return set()


def _first_sentence(context: str) -> str:
    text = _norm(context)
    if not text:
        return ""
    cut = len(text)
    for sep in ("\n", "。", "！", "？", "；", ";", ".", "!", "?"):
        idx = text.find(sep)
        if idx != -1:
            cut = min(cut, idx)
    return text[:cut][:300]


_TIER_ORDER = ("explicit", "directive")


def _candidate_tiers(context: str) -> dict[str, list[str]]:
    tiers: dict[str, list[str]] = {"explicit": [], "directive": []}

    def _add(tier: str, name: str) -> None:
        _n = _norm(name).strip(".-")
        if not _n or _n.lower() in _STOPWORDS or _n in tiers[tier]:
            return
        tiers[tier].append(_n)

    text = _norm(context)
    if not text:
        return tiers
    for m in _NAMED_MARKER_RE.finditer(text):
        _add("explicit", m.group(1))
    head = _first_sentence(text)
    lowered = head.lower()
    for m in _SKILL_TOKEN_RE.finditer(head):
        token = m.group(0)
        tail = lowered[m.end():m.end() + 12]
        if any(tail.lstrip().startswith(w) for w in _DIRECTIVE_WORDS):
            _add("directive", token)
    return tiers


def _tier_candidates(tiers: dict[str, list[str]]) -> list[str]:
    out: list[str] = []
    for tier in _TIER_ORDER:
        for name in tiers.get(tier, []):
            if name not in out:
                out.append(name)
    return out


def context_named_skill(context, repo_key: str) -> str:
    tiers = _candidate_tiers(context)
    candidates = _tier_candidates(tiers)
    if not candidates:
        return ""
    active = _active_names(candidates, repo_key)
    if not active:
        return ""
    for tier in _TIER_ORDER:
        hits = [c for c in tiers.get(tier, []) if c in active]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            return ""
    return ""


def select_target_skill(payload, context, repo_key: str) -> dict:
    empty = {"skill_name": "", "skill_id": 0, "skill_path": "",
             "origin": "", "reason": ""}
    name, skill_id = parse_explicit_skill(payload)
    if name or skill_id:
        # Issue #6499：显式携带 owner id 且平台已降级放行时，user 档技能按 owner 授权解析；
        # 默认 deny 时 allow_user=False，维持 repo→official 口径。
        _uid = _explicit_user_id(payload)
        _allow_user = bool(_uid) and _mismatch_policy_allows_user()
        try:
            from src.domains.mgmt.public import resolve_skill_dispatch
            res = resolve_skill_dispatch(
                name, skill_id, repo_key=repo_key, user_id=_uid,
                allow_user=_allow_user)
        except Exception as _re:
            # Issue #6820 A：显式/点名技能路径曾吞掉所有解析异常，把 name 与 skill_id
            # 错档原样下发。绑定的 name/id 分属不同技能是不可恢复的派发错误，必须
            # 上抛，由 A2A 入口按可重试拒绝处理，不能降级入队。
            from src.domains.mgmt.public import skill_dispatch_binding_error
            if isinstance(_re, skill_dispatch_binding_error()):
                raise
            res = {}
        out_name = _norm(res.get("skill_name")) or name
        out_id = int(res.get("skill_id") or skill_id or 0)
        if out_name or out_id:
            return {
                "skill_name": out_name,
                "skill_id": out_id,
                "skill_path": _norm(res.get("skill_path")) or out_name,
                "origin": ORIGIN_EXPLICIT,
                "reason": "explicit_skill_field",
            }
    if context_named_enabled():
        named = context_named_skill(context, repo_key)
    else:
        # 关闭时不做活跃名解析（不为一句提示付一次 DB 查询），只按标记正则留痕，
        # 让「正文点了技能却没生效」在事件日志里可查。
        named = ""
        if _NAMED_MARKER_RE.search(_norm(context)):
            from src.kernel.config import log  # noqa: PLC0415
            log.info(f"A2A: handoff context mentions a skill target but "
                     f"{CONTEXT_NAMED_ENV}=off; keeping node binding "
                     f"(payload.skill/skill_id still honoured)")
    if named:
        try:
            from src.domains.mgmt.public import resolve_skill_dispatch
            res = resolve_skill_dispatch(
                named, 0, repo_key=repo_key, allow_user=False)
        except Exception:
            res = {}
        # 本仓解析不到（如跨仓同名 repo 技能在活跃名集合里被误判）→ 不下发，
        # 回落调用方既有绑定，避免 context_named 指向本仓不存在的技能物化失败。
        if not int((res or {}).get("skill_id") or 0):
            return empty
        return {
            "skill_name": _norm(res.get("skill_name")) or named,
            "skill_id": int(res.get("skill_id") or 0),
            "skill_path": _norm(res.get("skill_path")) or named,
            "origin": ORIGIN_CONTEXT_NAMED,
            "reason": "context_named_skill",
        }
    return empty

def apply_target_skill(payload, context, repo_key: str, skill_name: str = "",
                       skill_id: int = 0, skill_path: str = "",
                       skill_origin: str = "") -> tuple[str, int, str, str]:
    try:
        result = select_target_skill(payload, context, repo_key)
    except Exception as _ae:
        # Issue #6820 A：select 已对错档上抛，这里不能再吞回调用方旧绑定。
        from src.domains.mgmt.public import skill_dispatch_binding_error
        if isinstance(_ae, skill_dispatch_binding_error()):
            raise
        return skill_name, int(skill_id or 0), skill_path, skill_origin
    if result.get("skill_name") or result.get("skill_id"):
        _name = _norm(result.get("skill_name")) or ""
        return (_name, int(result.get("skill_id") or 0),
                _norm(result.get("skill_path")) or _name,
                _norm(result.get("origin")))
    return skill_name, int(skill_id or 0), skill_path, skill_origin
