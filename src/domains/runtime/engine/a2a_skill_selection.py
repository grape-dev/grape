"""Issue #6233: A2A 交办目标技能选择（context 点名优先于场景节点绑定）。

背景：A2A 交办在 context 里显式点名下游技能（如 ``flywheel-gate 接办``）时，
派发侧仍以场景节点绑定的技能（如 ``flywheel-review``）物化，执行体拿到错的
SKILL.md。本模块提供纯函数选择层，供 A2A 派发入口解析目标技能：

优先级（高 → 低）：
1. 随单显式字段 ``payload.skill_id`` / ``payload.skill`` / ``payload.skill_name``
   / ``payload.target_skill``（最可靠，``origin="explicit"``）；
2. context 文本里显式命名的、**已注册**的技能（``origin="context_named"``）；
3. 以上都没有 → 返回空（调用方保持既有节点绑定 / 会话绑定行为，
   ``origin="bound"`` 由调用方标注）。

只识别注册过的 repo/official 技能名；多个候选无法消歧时回落绑定并留日志，
避免把描述性文字误当技能名。
"""
from __future__ import annotations

import re

ORIGIN_EXPLICIT = "explicit"
ORIGIN_CONTEXT_NAMED = "context_named"
ORIGIN_BOUND = "bound"

#: 技能名候选 token：字母开头，允许字母/数字/下划线/连字符/点。
_SKILL_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{2,}")
#: 显式命名标记（"目标技能 xxx" / "skill: xxx" / "使用技能 xxx"）。
_NAMED_MARKER_RE = re.compile(
    r"(?:目标技能|下游技能|使用技能|target_skill|skill_id|skill)"
    r"\s*[:：=]?\s*([A-Za-z][A-Za-z0-9_.-]{1,})",
    re.IGNORECASE)
#: 点名后接动作词（"flywheel-gate 接办/接手/处理…"）。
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


def parse_explicit_skill(payload) -> tuple[str, int]:
    """从 payload 读显式目标技能（名字 + skill_id）。

    支持 ``skill_id`` / ``target_skill_id`` 与
    ``skill`` / ``skill_name`` / ``target_skill``。值非法时按缺失处理。
    """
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
    """返回候选里仍启用的 repo/official 技能名（限定作用域，避免 user 档误绑）。"""
    names = [n for n in candidates if n]
    if not names:
        return set()
    try:
        from src.domains.runtime.public import skill_names_active_scoped
        return set(skill_names_active_scoped(names, scopes=("repo", "official")))
    except Exception:
        return set()


def _first_sentence(context: str) -> str:
    """取首句（到第一个句末符），限定 300 字符，避免全文弱候选误判。"""
    text = _norm(context)
    if not text:
        return ""
    cut = len(text)
    for sep in ("\n", "。", "！", "？", "；", ";", ".", "!", "?"):
        idx = text.find(sep)
        if idx != -1:
            cut = min(cut, idx)
    return text[:cut][:300]


_TIER_ORDER = ("explicit", "directive", "weak")


def _candidate_tiers(context: str) -> dict[str, list[str]]:
    """按优先级分档收集 context 中的技能名候选（去重保序）。

    - ``explicit``：显式标记（目标技能/skill=），可出现在全文；
    - ``directive``：首句「token + 动作词」形态（Spec：`flywheel-gate 接办`）；
    - ``weak``：首句**句首**的连字符/下划线 token（技能名典型形态，最低档兜底）。

    分层取档、档内多命中才判歧义；禁止把三档并成一池（会误判交接正文里同时
    出现的源/目标技能为歧义而回落 bound）。
    """
    tiers: dict[str, list[str]] = {"explicit": [], "directive": [], "weak": []}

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
    head_lstripped = head.lstrip()
    lowered = head.lower()
    for m in _SKILL_TOKEN_RE.finditer(head):
        token = m.group(0)
        tail = lowered[m.end():m.end() + 12]
        if any(tail.lstrip().startswith(w) for w in _DIRECTIVE_WORDS):
            _add("directive", token)
        # 弱候选只在首句句首出现时兜底，避免正文顺带提及（如「沿用 xxx」）被误当点名。
        if ("-" in token or "_" in token) and head_lstripped.startswith(token):
            _add("weak", token)
    return tiers


def _tier_candidates(tiers: dict[str, list[str]]) -> list[str]:
    out: list[str] = []
    for tier in _TIER_ORDER:
        for name in tiers.get(tier, []):
            if name not in out:
                out.append(name)
    return out


def context_named_skill(context, repo_key: str) -> str:
    """从 context 文本解析显式命名的已注册技能名；无法唯一确定时返回空串。

    分层优先（explicit → directive → weak），逐档选取：
    - 某档恰好命中一个已注册技能 → 返回该技能；
    - 某档命中多个已注册技能 → 档内歧义，返回空（调用方回落绑定并记日志）；
    - 某档无命中 → 继续下一档；全部无命中 → 返回空。
    """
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
    """解析 A2A 目标技能，返回 ``{skill_name, skill_id, skill_path, origin, reason}``。

    ``origin`` 为空串表示未点名（调用方保持既有绑定行为）。解析失败不抛异常。
    """
    empty = {"skill_name": "", "skill_id": 0, "skill_path": "",
             "origin": "", "reason": ""}
    name, skill_id = parse_explicit_skill(payload)
    if name or skill_id:
        try:
            from src.domains.mgmt.public import resolve_skill_dispatch
            res = resolve_skill_dispatch(
                name, skill_id, repo_key=repo_key, allow_user=False)
        except Exception:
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
    named = context_named_skill(context, repo_key)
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
    """解析目标技能并覆盖既有绑定态；未点名时原样返回（调用方保持 bound）。

    三个 A2A 入口（/api/a2a、跨流水线交办、clarify 续跑）共用本函数，避免各处
    「select_target_skill + 覆盖 skill 变量」逻辑重复而漂移。
    """
    try:
        result = select_target_skill(payload, context, repo_key)
    except Exception:
        return skill_name, int(skill_id or 0), skill_path, skill_origin
    if result.get("skill_name") or result.get("skill_id"):
        _name = _norm(result.get("skill_name")) or ""
        return (_name, int(result.get("skill_id") or 0),
                _norm(result.get("skill_path")) or _name,
                _norm(result.get("origin")))
    return skill_name, int(skill_id or 0), skill_path, skill_origin
