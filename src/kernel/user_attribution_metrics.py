"""需求归属解析指标（Issue #6125）：归因命中/未命中与认领回填的可观测面。

背景
----
`_get_user_id_by_gitcode`（`src/domains/runtime/issues_center.py`）此前在身份域与
`unified_user_mapping` 两跳全 miss 时只有一行进程 WARNING：生产 1 小时 12 条 miss
（普通用户 + 7 个 `gcw_*` 机器人账号 + 机器人自身），归属被永久写成 `user_id=0`，
个人看板与 `scope=user` 引擎派发口径失真，而运维侧**没有任何指标可看**。

本模块把每一次解析结果变成一条计数：

    grape_user_attribution_total{outcome, provider, repo}

    outcome = identity_hit    身份域（external_identities）命中
    outcome = um_hit          unified_user_mapping provider 列命中（兜底链）
    outcome = bot_hit         平台 / 仓库 bot 身份命中（actor 即机器人账号自身）
    outcome = miss            全 miss → 落「待认领台账」
    outcome = pending_claim   miss 的登录名解析成功 → 认领 + 回填历史归属
    outcome = other           枚举外（防御性归并，避免基数膨胀）

label 基数有界：`outcome` 是固定枚举；`provider` ≈ 平台卡数量；`repo` 是**仓库维度**
（与既有 per-repo 指标 `grape_repo_dispatch_busy_total{repo}` /
`grape_webhook_token_mismatch_total{repo}` 同口径，仓库数远小于用户名数）。
**用户名/登录名永不进 label** —— 明细落日志与台账表
`grape_t_user_attribution_pending`。

install 前全部 no-op（worker 包不带 prometheus_client 也能 import），口径与
`src/kernel/webhook_metrics.py` / `src/kernel/issue_entry_metrics.py` 一致；
收集器由 `src/domains/insight/observability/__init__.py` 启动时 `install(registry)`。
"""
from __future__ import annotations

import logging
import threading
from typing import Any

log = logging.getLogger(__name__)

METRIC = "grape_user_attribution_total"

OUTCOME_IDENTITY_HIT = "identity_hit"
OUTCOME_UM_HIT = "um_hit"
OUTCOME_BOT_HIT = "bot_hit"
OUTCOME_MISS = "miss"
OUTCOME_PENDING_CLAIM = "pending_claim"
OUTCOME_OTHER = "other"

#: provider / repo label 的长度上界（与库列宽同口径：provider VARCHAR(32)，repo 191）
_LABEL_MAX_LEN = 32
_REPO_LABEL_MAX_LEN = 191

#: 固定枚举（label 基数靠它守住；枚举外一律折到 other）
OUTCOMES = (OUTCOME_IDENTITY_HIT, OUTCOME_UM_HIT, OUTCOME_BOT_HIT,
            OUTCOME_MISS, OUTCOME_PENDING_CLAIM, OUTCOME_OTHER)

_LOCK = threading.Lock()
#: [{"registry", "counter"}]
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把归属计数注册进给定 CollectorRegistry（按 registry 幂等）。

    返回 True 表示本次完成注册；同一 registry 二次调用返回 False。
    依赖缺失（无 prometheus_client）或重名（ValueError）只降级为 no-op，
    绝不让 import 本模块的进程在启动期抛异常。
    """
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            counter = Counter(
                METRIC,
                "Issue/event attribution resolutions by outcome, provider and repo (Issue #6125).",
                ["outcome", "provider", "repo"],
                registry=registry,
            )
        except (ImportError, ValueError):
            return False
        _INSTALLS.append({"registry": registry, "counter": counter})
        return True


def reset_installs() -> None:
    """测试用：清空已注册收集器（生产不调用）。"""
    with _LOCK:
        _INSTALLS.clear()


def _norm_outcome(outcome: Any) -> str:
    o = str(outcome or "").strip().lower()
    return o if o in OUTCOMES else OUTCOME_OTHER


def _norm_provider(provider: Any) -> str:
    """provider 归一（label 限枚举形态）：空值/超长/非 ASCII 折到 other。"""
    p = str(provider or "").strip().lower()
    if not p or len(p) > _LABEL_MAX_LEN or not p.isascii():
        return "other"
    return p


def _norm_repo(repo: Any) -> str:
    """repo label 归一：空串表示「无仓库上下文」；超长截断（列宽 191 口径）。"""
    r = str(repo or "").strip()
    return r[:_REPO_LABEL_MAX_LEN]


def record(outcome: str, provider: Any = "", repo: Any = "") -> None:
    """记一次归属解析结果（未安装指标或计数异常时为 no-op，绝不影响解析）。"""
    o = _norm_outcome(outcome)
    p = _norm_provider(provider)
    r = _norm_repo(repo)
    with _LOCK:
        insts = list(_INSTALLS)
    for inst in insts:
        try:
            inst["counter"].labels(outcome=o, provider=p, repo=r).inc()
        except (ValueError, TypeError, AttributeError, RuntimeError) as e:  # pragma: no cover
            log.debug(f"user_attribution metric inc skipped: {e}")
