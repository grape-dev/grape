"""服务端能力注册表（Issue #4358）——`/api/health` 的 `capabilities` 真值唯一来源。

## 为什么

能力协商此前只能单向（`POST /api/takeover/sessions` 的 `client_version` + `supports`），
kit / 旧端在握手前无从查询服务端支持哪些能力，只能「探测失败 → 静默降级」。本模块把
「能力名 → 真值谓词」集中一处，让免鉴权 `/api/health` 一次性如实自报。

## 契约（对外）

- `CAPABILITIES` 的键是**对外能力名**（`takeover_bundle.v2` / `skills.multi` /
  `next_seq` / `review.decide`）。能力名一旦发布即为对外契约，改名须按
  `src/api/contract_versioning.py` 的契约版本流程 bump。
- `resolve_capabilities()` 返回**已实现能力名列表**（注册表顺序）；`list[str]` 形态下
  「不出现」即不支持，避免同名能力双真值表述。
- 谓词返回 `False` 或抛异常一律按**未实现**处理：health 不得 500，也不得谎报支持。

## 实现落点（谓词判定什么 ⇒ 能力实装时须落在哪）

禁止在本文件里把真值改写成 `True` —— 谓词只读真实实现落点：

| 能力 | 落点 | 判定 |
|------|------|------|
| `takeover_bundle.v2` | `src/domains/runtime/engine/takeover.py` 模块常量 `BUNDLE_SCHEMA_VERSION`（int） | `>= 2`：bundle 实际产出 schema 版本 ≥ 2 |
| `skills.multi` | 同模块常量 `BUNDLE_SKILL_MODEL`（str，`single` / `multi`） | `== "multi"`：一个 bundle 承载多个 skill |
| `next_seq` | 路由模块 `router.routes`（任务 / 事件路由） | 存在「客户端发布前预取下一个 seq」端点 |
| `review.decide` | 路由模块 `router.routes`（Issue / review 路由）+ takeover 会话授权链 | review 决策端点已对 takeover 会话（`tko_`）开放 |

基线代码四项均无上述落点（bundle 只有 `instructions.template_version`，bundle
`capabilities` 只有 `supports_progress/finish/abort`；issues 路由只有 `review-pass` /
`review-reject` 状态流转，且只接受 `tk_` 会话、没有 takeover 决策授权）⇒ 实装前四项
一律不出现。

`review.decide` 的落点按同批 #4359（`tko_ review_decide`，方案 A）的实际形态对齐：
不改端点路径，而是在 review-pass / review-reject 上补 takeover 会话授权
（`_takeover_review_context` / `_session_devops_issue(allow_takeover_review=...)`）。
落点改名时须同步更新本谓词，否则能力会漏报（漏报是安全方向，但仍是缺陷）。

路由类能力判定的是**路由模块声明**（`APIRouter.routes`，即 `@router.*` 装饰器注册的
端点表）而不是某个进程的运行中 app：`/api/health` 在 mgmt / insight / dev 多个进程都挂载，
用运行中 app 判定会让同一能力在不同进程给出不同真值。
"""

from __future__ import annotations

import importlib
import inspect
import logging
import re
from typing import Callable

log = logging.getLogger(__name__)

#: 对外能力名 → 真值谓词（零参，返回 bool）。顺序即 `capabilities` 列表顺序。
CAPABILITIES: dict[str, Callable[[], bool]] = {}

#: 路由类能力的候选落点模块（端点实装可能落在这几处的任一个）。
_ROUTE_MODULES: dict[str, tuple[str, ...]] = {
    # 现有 review-pass / review-reject 在 issues 路由；review 决策若拆独立模块也算落点。
    "review.decide": (
        "src.domains.runtime.routes.issues",
        "src.domains.runtime.routes.reviews",
    ),
    # 任务上报在 runtime 路由；seq 语义也可能落在 events 路由。
    "next_seq": (
        "src.domains.runtime.routes.runtime",
        "src.domains.runtime.routes.events",
    ),
}

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")

#: seq 预取语义的动词面（端点路径/operation_id 里与 `seq` 同现即视为预取端点）。
_SEQ_PREFETCH_HINTS = frozenset({"next", "reserve", "peek"})

#: review 决策语义的动词面：端点路径/operation_id 里与 `review` 同现即视为决策端点
#: （现网 review-pass / review-reject，以及将来可能出现的 review-decide）。
_REVIEW_DECIDE_HINTS = frozenset({"pass", "reject", "decide", "decision"})


# --------------------------------------------------------------------------
# 谓词：bundle 契约（真实实现落点 = bundle 构建方的模块常量）
# --------------------------------------------------------------------------

def _bundle_builder():
    """bundle 构建模块（惰性导入：health 探针不能把运行时引擎拖进模块导入期）。"""
    from src.domains.runtime.engine import takeover as _takeover

    return _takeover


def _takeover_bundle_v2() -> bool:
    """bundle 是否产出 schema 版本 ≥ 2。

    落点：`engine/takeover.py` 的 `BUNDLE_SCHEMA_VERSION`。未声明即 bundle 没有
    顶层 schema 版本——客户端无从区分 v1/v2，不能自报支持。
    """
    return int(getattr(_bundle_builder(), "BUNDLE_SCHEMA_VERSION", 0) or 0) >= 2


def _skills_multi() -> bool:
    """一个 bundle 是否可承载多个 skill（`skills.multi`）。

    落点：`engine/takeover.py` 的 `BUNDLE_SKILL_MODEL`。当前 bundle 的
    `task.skill` 是单个技能名，实装多技能单次 bundle 时须声明 `multi`。
    """
    declared = getattr(_bundle_builder(), "BUNDLE_SKILL_MODEL", "") or ""
    return str(declared).strip().lower() == "multi"


# --------------------------------------------------------------------------
# 谓词：路由类能力（真实实现落点 = 路由模块声明的端点）
# --------------------------------------------------------------------------

def _candidate_modules(module_paths: tuple[str, ...]):
    """逐个导入候选落点模块；不可用（尚未实装 / 导入失败）的落点跳过。"""
    for module_path in module_paths:
        try:
            yield importlib.import_module(module_path)
        except Exception as exc:  # noqa: BLE001 - 候选落点不可用 ≠ health 失败
            log.debug(f"capabilities: probe module {module_path} unavailable: {exc}")


def _declares_endpoint_in_module(module, anchor: str, hints: frozenset[str]) -> bool:
    """该模块的 `router.routes` 里是否有一条端点同时出现 `anchor` 与 `hints` 任一词。

    `anchor` 同时接受单复数形态（`review` / `reviews`、`seq` / `seqs`），避免端点
    落在 `/api/reviews/*` 这类复数资源路径上时谓词假阴性。
    """
    anchor_forms = (anchor, anchor + "s")
    router = getattr(module, "router", None)
    for route in getattr(router, "routes", None) or []:
        text = f"{getattr(route, 'path', '')} {getattr(route, 'operation_id', '') or ''}"
        toks = frozenset(t for t in _TOKEN_SPLIT_RE.split(text.lower()) if t)
        if toks & hints and any(form in toks for form in anchor_forms):
            return True
    return False


def _declares_endpoint(module_paths: tuple[str, ...], anchor: str, hints: frozenset[str]) -> bool:
    """端点存在性判定：任一候选落点模块声明了对应的端点。"""
    return any(_declares_endpoint_in_module(m, anchor, hints)
               for m in _candidate_modules(module_paths))


def _next_seq() -> bool:
    """是否存在「客户端发布前预取下一个 seq」的端点（`next_seq`）。

    基线只有服务端内部的 `service.peek_next_seq()`（上报批次预留 seq），客户端拿到的
    `seq_start` 是**发布后**回执，不是握手前的预取语义 ⇒ 未实现。
    """
    return _declares_endpoint(_ROUTE_MODULES["next_seq"], "seq", _SEQ_PREFETCH_HINTS)


def _review_decide() -> bool:
    """review 决策是否可由 takeover 会话（`tko_`）落地（`review.decide`）。

    基线 issues 路由只有 `/pending-review`、`/review-pass`、`/review-reject`
    （Issue 状态流转），且只接受 `tk_` 会话、没有 takeover 决策授权 ⇒ 未实现。
    落点见模块 docstring：授权链（`_takeover_review_context` 或
    `_session_devops_issue(allow_takeover_review=...)`）+ review 决策端点。
    """
    for module_path in _ROUTE_MODULES["review.decide"]:
        try:
            module = importlib.import_module(module_path)
        except Exception as exc:  # noqa: BLE001 - 候选落点不可用 ≠ health 失败
            log.debug(f"capabilities: probe module {module_path} unavailable: {exc}")
            continue
        if _declares_endpoint_in_module(module, "review", _REVIEW_DECIDE_HINTS) \
                and _accepts_takeover_review(module):
            return True
    return False


def _accepts_takeover_review(module) -> bool:
    """该路由模块是否已把 review 决策授权给 takeover 会话（Issue #4359 授权链落点）。"""
    if hasattr(module, "_takeover_review_context"):
        return True
    guard = getattr(module, "_session_devops_issue", None)
    if not callable(guard):
        return False
    try:
        return "allow_takeover_review" in inspect.signature(guard).parameters
    except (TypeError, ValueError):  # 签名不可得（C 扩展 / 装饰器遮蔽）
        return False


CAPABILITIES.update({
    "takeover_bundle.v2": _takeover_bundle_v2,
    "skills.multi": _skills_multi,
    "next_seq": _next_seq,
    "review.decide": _review_decide,
})


def resolve_capabilities() -> list[str]:
    """返回**已实现**能力名列表（注册表顺序）。

    谓词抛异常按未实现处理：能力判定失败不能让免鉴权 health 变成 500，更不能
    反过来谎报支持（客户端据此做握手决策，误报比漏报更贵）。
    """
    resolved: list[str] = []
    for name, predicate in CAPABILITIES.items():
        try:
            implemented = bool(predicate())
        except Exception as exc:  # noqa: BLE001 - 见 docstring：判定失败 = 未实现
            log.debug(f"capabilities: predicate {name} failed: {exc}")
            implemented = False
        if implemented:
            resolved.append(name)
    return resolved