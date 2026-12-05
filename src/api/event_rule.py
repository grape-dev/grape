"""Webhook 事件 action 过滤规则（Issue #49）：可配置的 L1 准入判定。

规则存 DB 表 `event_action_filter`（DDL 在 `src/domains/mgmt/schema_ddl.py`，表归 mgmt 域，
读口只走 `mgmt.public.event_action_filter_enabled_rows()`），run_pipeline L1 命中时调用本模块
判定事件是否有效/副作用短路/过滤。

多 VCS 扩展（Issue #49 multi-vcs）：规则支持 vcs_source 维度，
平台专属规则优先匹配，通用规则（vcs_source=''）作为 fallback。

参见 issue-49-multi-vcs-extension-design.md §3.6
"""
import json
import re
import time as _time

from src.kernel.config import log
from src.kernel.event_scope import COMMENT_EVENT_TYPES as _COMMENT_EVENT_TYPES
from src.domains.runtime.vcs.event_types import pr_update_triggers_subscription

# Issue #5365：Agent 自写回执评论前缀（正文以 ``[<Role> Agent]`` 开头）。
# 严格锚定正文起始（允许前导空白），角色名限 1–80 个非换行/右括号字符，
# 以 `` Agent]`` 收尾，避免误伤真人正文中偶然出现的中括号。
AGENT_SELF_COMMENT_PREFIX_RE = re.compile(r"^\s*\[([^\]\n]{1,80}?)\s+Agent\]", re.IGNORECASE)

# 规则缓存（进程内 TTL，避免每次事件都查库）
# 结构: {(vcs_source, event_type): {action: rule}}
_RULES = None
_RULES_TS = 0.0
_RULES_TTL = 30.0  # 30s 内复用缓存，热生效延迟 ≤30s


def _load_from_db():
    """从 event_action_filter 表加载启用规则为 {(vcs_source, event_type): {action: rule}}。

    表归 mgmt 域，读口只有 `mgmt.public.event_action_filter_enabled_rows()` 一份：
    任意拓扑（自有 DSN → mgmt 连接；单库 / 测试 → 进程主库）跑同一份 SQL，
    本模块不再持进程库句柄、不再拼 SQL、也不再靠 PRAGMA 探列。
    """
    from src.domains.mgmt import public as _mgmt_public  # noqa: PLC0415 - 延迟导入避免 api 顶层拉域模块

    rules = {}
    try:
        rows = _mgmt_public.event_action_filter_enabled_rows()
        for r in rows:
            evt, act, allow = r[0], r[1], r[2]
            actor = r[3] or "any"
            req = r[4] or ""
            block = r[5] or ""
            se = r[6] or ""
            vcs = (r[7] or "") if len(r) > 7 else ""

            def _parse(s):
                if not s:
                    return []
                try:
                    v = json.loads(s)
                    return v if isinstance(v, list) else [s]
                except Exception:
                    return [s]

            key = (vcs, evt)
            rules.setdefault(key, {})[act] = {
                "allow": allow,
                "actor": actor,
                "require_changes": _parse(req),
                "block_changes": _parse(block),
                "handle_side_effect": se,
            }
    except Exception as e:
        log.warning(f"event_action_filter load failed: {e}")
    return rules


def load_event_action_rule(force=False) -> dict:
    """返回 {(vcs_source, event_type): {action: rule}}，带 TTL 缓存。"""
    global _RULES, _RULES_TS
    now = _time.time()
    if force or _RULES is None or (now - _RULES_TS) > _RULES_TTL:
        _RULES = _load_from_db()
        _RULES_TS = now
    return _RULES or {}


def _get_actor(payload: dict, bot_usernames=None) -> str:
    """从 payload 判断操作者类型：user / bot / unknown。

    ``bot_usernames``：调用方已取的 bot 账号集合；传入时不再重复查库
    （Issue #6072 热路径复用，避免每事件多次 DB 扫描）。
    """
    actor_name = ""
    for key in ("user_name", "actor"):
        if isinstance(payload, dict) and payload.get(key):
            actor_name = str(payload[key])
            break
    if not actor_name and isinstance(payload, dict):
        u = payload.get("user") or {}
        if isinstance(u, dict):
            actor_name = str(u.get("username") or u.get("login") or "")
    if not actor_name and isinstance(payload, dict):
        s = payload.get("sender") or {}
        if isinstance(s, dict):
            actor_name = str(s.get("username") or s.get("login") or "")
    if not actor_name:
        return "unknown"
    if bot_usernames is None:
        from src.domains.mgmt.user.db import get_all_bot_usernames
        bots = set(get_all_bot_usernames())
    else:
        bots = {str(u) for u in bot_usernames if u}
    return "bot" if actor_name in bots else "user"


def extract_comment_body(payload: dict) -> str:
    """评论正文（GitCode/GitHub/Gitee payload 形态统一取值）。"""
    if not isinstance(payload, dict):
        return ""
    _oa = payload.get("object_attributes") or {}
    if not isinstance(_oa, dict):
        _oa = {}
    _cm = payload.get("comment") or {}
    if not isinstance(_cm, dict):
        _cm = {}
    return str(_oa.get("note") or _cm.get("body") or payload.get("body") or "")


def _username_of(obj) -> str:
    if not isinstance(obj, dict):
        return ""
    for key in ("username", "login", "name"):
        val = obj.get(key)
        if val:
            return str(val)
    return ""


def _username_of_str(val) -> str:
    """扁平字符串账号字段（如 payload.user_name）→ 去空白字符串，非法返回空串。"""
    if isinstance(val, str):
        return val.strip()
    return str(val).strip() if val else ""


def extract_comment_author(payload: dict) -> str:
    """**评论作者**（严格口径，Issue #6072）。

    只读评论/Note 自身的作者字段（顶层 ``user_name``、``object_attributes.author``、
    ``comment.user``、顶层 ``user``/``sender``），**不**回退到 ``issue.user`` 或
    ``pusher``。``user_name`` 与仓内 GitCode actor 口径一致（``vcs/gitcode.py``
    ``_extract_actor`` 的首选字段）；旧实现漏读它会让仅带 ``user_name`` 的 bot
    评论绕过作者过滤。旧 ``_get_actor`` 在缺 ``user`` 时会拿 Issue 作者兜底，导致
    bot 评论被记成人类作者，绕过下游自循环拦截并再次唤起上游阶段；评论作者过滤
    必须以此为准。无作者信息返回空串（不臆造）。
    """
    if not isinstance(payload, dict):
        return ""
    name = _username_of_str(payload.get("user_name"))
    if name:
        return name
    _oa = payload.get("object_attributes")
    if isinstance(_oa, dict):
        name = _username_of(_oa.get("author"))
        if name:
            return name
    _cm = payload.get("comment")
    if isinstance(_cm, dict):
        name = _username_of(_cm.get("user"))
        if name:
            return name
    for key in ("user", "sender"):
        name = _username_of(payload.get(key))
        if name:
            return name
    return ""


def _bot_usernames() -> set:
    """平台 bot 账号集合（含托管仓 bot_username + 全局 bot）；查询失败返回空集。"""
    try:
        from src.domains.mgmt.user.db import get_all_bot_usernames

        return {str(u) for u in (get_all_bot_usernames() or []) if u}
    except Exception as e:  # noqa: BLE001 - 读失败不升级为拦截
        log.warning(f"event_rule bot identity lookup failed: {e}")
        return set()


def is_bot_comment_author(payload: dict, bot_usernames=None) -> bool:
    """评论作者是否为平台 bot 自身账号（Issue #6072 作者过滤）。

    ``bot_usernames``：调用方已取的 bot 名单（热路径复用）；缺省时现查。
    """
    author = extract_comment_author(payload)
    if not author:
        return False
    bots = (_bot_usernames() if bot_usernames is None
            else {str(u) for u in bot_usernames if u})
    return author in bots


def detect_agent_self_comment(payload: dict) -> str:
    """正文命中 ``[<Role> Agent]`` 前缀时返回角色名，否则返回空串。"""
    m = AGENT_SELF_COMMENT_PREFIX_RE.match(extract_comment_body(payload))
    return m.group(1).strip() if m else ""


def _resolve_action(payload: dict) -> str:
    """从 payload 提取 action（D2/D3，Issue #5302）。

    归一化 canonical 出口产出 ``_canonical_action``（canonical 动词：open/update/
    close/merge/reopen/comment）；守卫优先读它，其次兼容 ``_raw_action`` 与未归一
    载荷的 ``object_attributes.action``。规则表按 canonical 存，平台动词在入口翻译。
    """
    if not isinstance(payload, dict):
        return ""
    action = payload.get("_canonical_action", "")
    if not action:
        action = payload.get("_raw_action", "")
    if not action:
        action_obj = payload.get("object_attributes") or {}
        action = str(action_obj.get("action") or "").lower() if isinstance(action_obj, dict) else ""
    if not action:
        # GitHub 系顶层 action（未经归一化的原始载荷兜底）
        action = str(payload.get("action") or "").lower()
    return str(action).lower()


def _resolve_changes(payload: dict) -> dict:
    """从 payload 提取 changes：优先 _changes（归一化后写入），其次原始 changes。"""
    changes = payload.get("_changes")
    if changes is not None and isinstance(changes, dict):
        return changes
    raw_changes = (payload.get("changes") or {}) if isinstance(payload, dict) else {}
    return raw_changes if isinstance(raw_changes, dict) else {}


def evaluate_event_action(event_type: str, payload: dict, vcs_source: str = "",
                          repo_key: str = "", bot_usernames=None) -> dict:
    """L1 准入判定：返回 {decision, reason, actor_type, side_effect}。

    vcs_source: VCS 平台标识（gitcode/github/gitlab），空=通用规则。
    repo_key: 事件所属仓库（Issue #6072；当前作者过滤用平台级 bot 名单，预留给仓级）。
    bot_usernames: 调用方已取的 bot 账号集合（Issue #6072 热路径复用，
        避免评论作者过滤与 actor 判定各自重复查库）。
    匹配优先级：平台专属规则 → 通用规则（vcs_source=''）。

    decision:
      - "allow"      → 放行进入阶段路由
      - "skip"       → 过滤（写 event_skipped）
      - "side_effect"→ 执行副作用后短路（不进入 agent）
      - "no_rule"    → 无匹配规则，按放行处理（保守：不因缺规则误杀）
    """
    rules = load_event_action_rule()
    # Issue #6072：热点路径只取一次 bot 名单（缺省才回退现查），作者过滤与 actor 判定共用。
    _bots = None if bot_usernames is None else {str(u) for u in bot_usernames if u}

    def _actor_type():
        # 仅在调用方真的提供名单时传参，保持既有 monkeypatch 桩（单参 lambda）兼容。
        if _bots is None:
            return _get_actor(payload)
        return _get_actor(payload, bot_usernames=_bots)

    # Issue #5365：评论族内置来源过滤——正文以 ``[<Role> Agent]`` 开头的 Agent 自写
    # 回执评论不派发（与账号级 bot 自循环护栏互补：actor 不在 bot 名单时仍能兜底）。
    # 该判定先于规则匹配，即使无匹配规则（no_rule 默认放行）也按 skip 处理。
    if event_type in _COMMENT_EVENT_TYPES:
        _role = detect_agent_self_comment(payload)
        if _role:
            # Spec 技术方案 1：命中 Agent 自署名回执时在事件 payload 上落
            # ``self_generated=true`` 标记，供后续派发/审计按来源识别。
            if isinstance(payload, dict):
                payload["self_generated"] = True
                payload["self_generated_role"] = _role
            return {"decision": "skip",
                    "reason": f"agent_self_comment_prefix:{_role}",
                    "actor_type": _actor_type(), "side_effect": "",
                    "self_generated": True, "self_generated_role": _role}

        # Issue #6072：按**评论作者**（bot 自身账号）过滤，不再只依赖正文前缀。
        # 严格取评论作者（不回退 Issue 作者），避免 bot 评论被误记成人类作者后
        # 进入 stage 路由并重新唤起已结束的上游阶段（空转回执链）。
        if is_bot_comment_author(payload, bot_usernames=_bots):
            _author = extract_comment_author(payload)
            if isinstance(payload, dict):
                payload["self_generated"] = True
                payload["self_generated_role"] = "bot"
            return {"decision": "skip",
                    "reason": f"bot_self_comment:{_author}",
                    "actor_type": "bot", "side_effect": "",
                    "self_generated": True, "self_generated_role": "bot"}

    # 优先匹配平台专属规则
    evt_rules = rules.get((vcs_source, event_type))
    if evt_rules is None:
        # fallback 到通用规则
        evt_rules = rules.get(("", event_type)) or {}

    action = _resolve_action(payload)
    if not action:
        return {"decision": "no_rule", "reason": "no_action", "actor_type": _actor_type(), "side_effect": ""}

    # Issue #49 补充：PR update 无新 commit（审查/通过审查/纯元数据/reopen 等）→ 过滤
    # GitCode payload 无 commits 字段，用 oldrev 判断是否有新 commit
    # Issue #4185：目标分支变化（即使无新 commit）需放行，按新目标分支重新匹配 PR 订阅。
    if action == "update" and event_type in ("pull_request_opened", "pull_request_updated"):
        _update_triggers = pr_update_triggers_subscription(payload)
        if not _update_triggers:
            return {"decision": "skip", "reason": "no_commit_on_pr_update",
                    "actor_type": _actor_type(), "side_effect": ""}

    rule = evt_rules.get(action)
    if rule is None:
        return {"decision": "no_rule", "reason": f"no_rule:{action}",
                "actor_type": _actor_type(), "side_effect": ""}

    # actor 细分：规则限定 user/bot 时校验
    actor_type = _actor_type()
    if rule["actor"] and rule["actor"] != "any" and actor_type != rule["actor"]:
        return {"decision": "skip", "reason": f"actor_mismatch:{actor_type}!={rule['actor']}",
                "actor_type": actor_type, "side_effect": rule["handle_side_effect"]}

    changes = _resolve_changes(payload)

    _req = rule.get("require_changes") or []
    _block = rule.get("block_changes") or []
    _meaningful = any(k in changes for k in _req) if _req else True
    _blocked = [k for k in _block if k in changes]
    if _blocked and not _meaningful:
        return {"decision": "skip", "reason": f"block_changes:{action}:{','.join(_blocked)}",
                "actor_type": actor_type, "side_effect": rule["handle_side_effect"]}
    if _req and not _meaningful and not _blocked:
        return {"decision": "skip", "reason": f"no_meaningful_change:{action}",
                "actor_type": actor_type, "side_effect": rule["handle_side_effect"]}

    if rule["allow"] == 2:
        return {"decision": "side_effect", "reason": f"side_effect:{action}",
                "actor_type": actor_type, "side_effect": rule["handle_side_effect"]}
    if rule["allow"] == 1:
        return {"decision": "allow", "reason": f"allow:{action}",
                "actor_type": actor_type, "side_effect": rule["handle_side_effect"]}
    return {"decision": "skip", "reason": f"action_disallowed:{action}",
            "actor_type": actor_type, "side_effect": rule["handle_side_effect"]}
