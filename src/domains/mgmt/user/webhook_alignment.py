"""Issue #5374 S4：存量 webhook 验签密钥对齐 / 拒绝台账对账 / GitHub ping 校验。

背景（P1 生产缺陷）：GitHub 仓反复托管后，库内 `managed_repos.webhook_secret` 是新的、
VCS 侧 hook 仍是旧的（甚至仍是「OAuth token 即密钥」），GitHub 侧用库内密钥算签名 →
全部投递 403，外部仓建 issue 无反应。S1 修的是「新托管不再制造错位」，S4 负责把
**存量错位**收敛回单一事实源。

三条能力（都幂等、可重放、单仓失败不阻塞其余仓）：

1. `align_webhook_secrets()`：owner 模式且 `webhook_secret` 为空的已托管仓逐仓
   「生成密钥 → 删旧 hook → 建新 hook → 写库 → 清平台 token 列」。单仓失败记
   `webhook_pending`（host_status）后继续，绝不阻塞其余仓。
2. `reconcile_signature_rejects()`：读拒绝台账 `grape_t_obs_webhook_rejects`，
   **仅密钥类 reason** 触发该仓 rebuild；同仓 1h 冷却；只处理已托管仓。
   限定 reason 是为了不误伤 #4241 的 URL 漂移与「完全没带凭据」类拒绝。
3. `probe_github_webhook_ping()`：`github_web` 建/复用后 `POST .../hooks/{id}/pings`
   再轮询回读 `GET .../deliveries?per_page=5`（默认 3 次），**只认本次 ping 事件**，
   返回三态 `ok / mismatch / unavailable`：2xx 才算一致；拿到本次 ping 的非 2xx
   投递才判 `mismatch`（**唯一允许删旧重建的取值**）；读不到 ping 投递一律
   `unavailable`（保留 hook，不重建）。判定**只认本次探测产生的投递**：按
   `delivered_at` 过滤到 POST ping 的起始时刻之后，再只取其中最新一条判定——
   历史 ping 的 2xx 不能把当前不一致的 hook 判成健康（否则跳过重建，继续全量 403）。
   VCS 从不回读 hook 的 secret，纯读回比对不可行，ping 是唯一可用的正向判据。

调度：本模块既提供可被一次性脚本调用的纯函数，也提供
``start_webhook_alignment_scheduler()``（15min：存量对齐 + 拒绝台账对账），由
``src/api/server_tasks.py`` 的 ``start_mgmt_tasks`` **单点**登记、``stop_mgmt_tasks``
同组关闭（其余进程启动点不注册，避免 start/stop 生命周期错位与重复取消）；
与仓库既有 ``start_*_scheduler`` 机制一致（多实例经分布式锁串行，避免重复重建）。
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone

from src.kernel.config import log

#: 单仓对账冷却（秒）——同仓 1h 内最多重建一次，防「重建 → 拒绝 → 立刻再重建」风暴
COOLDOWN_SEC = 3600

#: 对齐失败落库的 host_status / step（前端「待重试」可见，不阻塞其它仓）
PENDING_STATUS = "webhook_pending"
PENDING_STEP = "webhook_alignment"

#: Issue #7037：平台上只有仓库 admin 才能建的 hook 在无托管人时落终态，
#: 不再进入 15min 重试队列（GitHub 对无权限建 hook 回伪 404，重试必然失败）。
ADMIN_REQUIRED_STATUS = "admin_required"
ADMIN_REQUIRED_STEP = "webhook_admin_required"

#: Issue #7037：对齐/重建失败的结构化载体。调用方按 ``error_code`` 分支，
#: 不再对文案做 ``in`` 匹配——文案一改，分类就静默退回 502。
WEBHOOK_ADMIN_REQUIRED = "REPO_ADMIN_REQUIRED"
WEBHOOK_SECRET_NOT_APPLICABLE = "WEBHOOK_SECRET_NOT_APPLICABLE"
WEBHOOK_URL_NOT_CONFIGURED = "WEBHOOK_URL_NOT_CONFIGURED"
WEBHOOK_NO_CREDENTIAL = "WEBHOOK_NO_CREDENTIAL"


class WebhookAlignError(RuntimeError):
    """一次对齐/重建失败的分类结果；``str()`` 仍是给人看的那句话。"""

    def __init__(self, error_code: str, message: str):
        super().__init__(message)
        self.error_code = error_code


from src.domains.mgmt.user.host_status import TERMINAL

#: Issue #7037：对齐失败可归入结果语义时落终态，不再每轮重试写原始 404。
#: 集合来自 ``host_status.TERMINAL``（唯一来源），不在本模块再手写一份——
#: 终态词表原先在四处各自枚举，新增一种就要同步四处，漏一处会出现
#: 「列表压平成缺凭据」或「重试队列永远不收敛」。
_TERMINAL_ALIGN_ACTIONS = frozenset(TERMINAL)

#: 可作为「仓库 admin 身份」的候选令牌来源。GitHub 用 bot token 建 hook 必 404；
#: 只有托管人个人令牌 / 历史 admin OAuth 令牌 / rc webhook 行（或调用方显式注入的
#: resolver 令牌）具备 admin 概率。bot 类候选不足以承担建 hook。
_ADMIN_CAPABLE_SOURCES = frozenset(
    {"host_user", "platform_column", "repo_credential", "resolver"})


def _admin_token_available(candidates) -> bool:
    """候选链里是否存在 admin 身份的令牌（按 source 判定，不读取令牌值）。"""
    return any(str(src or "") in _ADMIN_CAPABLE_SOURCES
               for src, _tok in (candidates or []))


def _github_without_admin(repo_key: str, cfg: dict, candidates) -> bool:
    """Issue #7037：GitHub 方言 + 无托管人 + 无 admin 令牌 → 需管理员授权。

    只对 GitHub webhook 方言生效（``github_web``）：该平台 webhook 只能由仓库 admin
    管理。其它平台（含 GitCode/Gitee/GitLab）保持既有路径，不改变行为。
    """
    if str((cfg or {}).get("webhook_dialect") or "") != "github_web":
        return False
    try:
        from src.domains.mgmt.user.db import get_host_user_id

        uid = str(get_host_user_id(repo_key) or "")
    except Exception as e:  # noqa: BLE001 - 读不到托管人按「无托管人」处理
        log.warning(f"webhook alignment: read host user failed ({repo_key}): {e}")
        uid = ""
    if uid and uid not in ("0", "None"):
        return False
    return not _admin_token_available(candidates)


def terminal_align_status(repo_key: str) -> str | None:
    """仓库已落的终态名（需管理员授权 / 已转移改名 / 已删除 / 凭据被拒），未落则 None。

    终态共享同一作用：重试队列与对账短路，避免每轮重写同一个失败。返回**具体**
    终态而不是布尔——对账 items 要按原样回填，四个终态的原因不能都归成「需授权」。
    """
    try:
        from src.domains.mgmt.user.db import get_host_status

        status = str(get_host_status(repo_key) or "")
        return status if status in _TERMINAL_ALIGN_ACTIONS else None
    except Exception as e:  # noqa: BLE001 - 状态读失败按未落终态，走正常判定
        log.warning(f"webhook alignment: read host status failed ({repo_key}): {e}")
        return None

#: 触发对账的「密钥类」reason。
#: 落库实际值来自 `insight.webhook_rejects.reject_reason`（`absent` / `mismatch`），
#: 指标侧另有 `signature_mismatch` / `token_mismatch`——三者都表示「凭据带了但与库内
#: 不一致」，`absent` 是「压根没带凭据」，属平台侧没配 Secret，重建无用，必须排除。
SIGNATURE_REASONS = ("mismatch", "signature_mismatch", "token_mismatch")


# ===== 数值出处（B2「五源」口径）=====
# 下列数值属「具名占位常量 + 待决策登记」（五源⑤）：本机无上游限流/大表分页/单轮耗时
# 实测数据，不写终值。登记位置：docs/issue-5374/plan.md「待决策清单」。
#: <undecided> ping 探测轮询次数：需 GitHub `deliveries` 生成时延分布（p50/p95）实测
_PING_ATTEMPTS = 3
#: <undecided> `deliveries?per_page=`：需实测投递生成节奏与多次轮询命中率
_DELIVERY_PAGE_SIZE = 5
#: <undecided> 两次轮询之间的等待（秒）：需同上时延分布实测
_PING_POLL_INTERVAL_SEC = 1.0
#: <undecided> 存量扫描分页大小：需 `managed_repos` 行数 + 单页持锁耗时实测
_PAGED_SCAN_SIZE = 200
#: 错误文本截断长度：全仓唯一定义在 `repo_manager.ERR_TEXT_MAX`（B2 单一来源）
from src.domains.mgmt.user.repo_manager import ERR_TEXT_MAX as _ERR_TEXT_MAX  # noqa: E402

#: <undecided> 拒绝台账对账窗口（秒）：默认对齐调度周期 15min。窗口越短漏报越多、越长
#: 越慢收敛；需按「拒绝发生 → 台账可见」延迟实测与调度周期定值。
RECONCILE_WINDOW_SEC = 900


def _audit_webhook_event(event_type: str, detail: dict) -> None:
    """写一条 insight 域审计留痕（C3/A11：跨域写经 public 接口，失败只告警）。"""
    try:
        from src.domains.insight import public as _insight_public

        _insight_public.audit_track_event(event_type, detail)
    except Exception as e:  # noqa: BLE001 - 审计失败不阻断对齐/重建
        log.warning(f"webhook audit failed ({event_type}): {e}")


def _record_outcome(provider: str, outcome: str) -> None:
    """对齐/对账结果计数（A13）。未安装 prometheus 时是 no-op。"""
    try:
        from src.kernel import webhook_metrics as _metrics

        _metrics.record_alignment(provider, outcome)
    except Exception as e:  # noqa: BLE001 - 指标绝不影响任务，但缺失必须可定位
        # CS3-01：此前裸 pass，指标恒缺也无法定位（本单出现过 Counter 未注册被吞的
        # 同类形状）。只降级为 debug，不阻断任务。
        log.debug(f"webhook alignment metric skipped (provider={provider}, "
                  f"outcome={outcome}): {e}")


# ===== Issue #7632：托管失败后的一次上游对账（带冷却） =====

#: 失败对账冷却（秒）。来源：
#: ① 上游配额推导：GitHub 认证 API 5000 请求/小时（GitHub Docs「Rate limits for the
#:    REST API」authenticated 档）⇒ 1.39 req/s；单仓 60s 一查 = 60 次/小时，占该预算 1.2%。
#: ② 现场观测：本次事故当天人工连点修复 8 分钟 15 次（≈32s 一次），60s 窗把同一波连点
#:    收敛为每仓每分钟最多 1 次上游查询。
#: 仍未测：单实例 60s 窗口内触发失败对账的**仓数**峰值（只影响冷启动抖动，不改变判定），
#: 已登记 docs/issue-7632/plan.md 待决策清单。
FAILURE_RECONCILE_COOLDOWN_SEC = 60

#: 冷却表条数上限（条）。来源：2026-12-21 只读统计现网管理库 managed_repos 表约 1.2k 行、
#: 仓数相当，其中绝大多数仓已有 hook。4096 = 该量级的数倍，单实例接管全量
#: 仍有充足余量；越界按最近使用淘汰最旧条目，只降低节流命中率，不改变判定语义。
_FAILURE_RECONCILE_MAX = 4096

#: 冷却表条目保留期（秒）。下界可推导：10 × 冷却窗（600s），保证仍在冷却中的仓不会
#: 被过期裁剪误淘汰而提前再对账一次；上界无需实测（条目过期即淘汰，内存有界）。
_FAILURE_RECONCILE_TTL_SEC = 600

#: 同仓最近一次失败对账占位时刻（进程内存：调用方都在请求路径，单实例语义；
#: 重启后多对账一次无害——对账是只读的）。
_FAILURE_RECONCILE_AT: dict[str, float] = {}

#: 冷却表的互斥锁：对账入口是同步 def（FastAPI 线程池并发），判定 + 占位 + 裁剪必须
#: 在同一把锁内完成。CS7-10：此前「查冷却」与「写冷却」分两次取锁，check-then-act 非
#: 原子——同仓并发失败出口可同时通过冷却、重复打上游并重复写状态与审计。
_FAILURE_RECONCILE_LOCK = threading.Lock()


def _prune_failure_reconcile_locked(now: float) -> None:
    """裁剪冷却表（调用方必须已持 ``_FAILURE_RECONCILE_LOCK``）。"""
    if not _FAILURE_RECONCILE_AT:
        return
    stale = [k for k, t in _FAILURE_RECONCILE_AT.items()
             if not t or (now - float(t)) > _FAILURE_RECONCILE_TTL_SEC]
    for k in stale:
        _FAILURE_RECONCILE_AT.pop(k, None)
    if len(_FAILURE_RECONCILE_AT) > _FAILURE_RECONCILE_MAX:
        keep = dict(sorted(list(_FAILURE_RECONCILE_AT.items()),
                           key=lambda kv: kv[1])[-_FAILURE_RECONCILE_MAX:])
        _FAILURE_RECONCILE_AT.clear()
        _FAILURE_RECONCILE_AT.update(keep)


def _failure_reconcile_last(rk: str) -> float:
    with _FAILURE_RECONCILE_LOCK:
        return float(_FAILURE_RECONCILE_AT.get(rk, 0.0) or 0.0)


def _acquire_reconcile_slot(rk: str, now: float) -> bool:
    """单锁内「判冷却 + 占位」：同仓并发失败出口只有一个能进对账（CS7-10）。

    返回 False = 仍在冷却窗内（调用方回 ``cooled``，不碰上游）。占位时刻同时也
    是对账完成后的冷却起点：结论需要冷却时不必二次写，只有「本次不冷却」的路径
    才调用 :func:`_release_reconcile_slot` 归还。
    """
    if not rk:
        return False
    with _FAILURE_RECONCILE_LOCK:
        _prune_failure_reconcile_locked(now)
        last = float(_FAILURE_RECONCILE_AT.get(rk, 0.0) or 0.0)
        if last and (now - last) < FAILURE_RECONCILE_COOLDOWN_SEC:
            return False
        _FAILURE_RECONCILE_AT[rk] = now
        return True


def _release_reconcile_slot(rk: str, stamp: float) -> None:
    """归还本次占位（结论不冷却时调用）；只回收自己那一次，避免覆盖并发写入。"""
    with _FAILURE_RECONCILE_LOCK:
        if float(_FAILURE_RECONCILE_AT.get(rk, 0.0) or 0.0) == float(stamp):
            _FAILURE_RECONCILE_AT.pop(rk, None)


def _mark_failure_reconcile(rk: str, now: float | None = None) -> None:
    """把冷却起点推到指定时刻（多令牌重试收尾用）。"""
    if not rk:
        return
    with _FAILURE_RECONCILE_LOCK:
        _FAILURE_RECONCILE_AT[rk] = time.time() if now is None else now


def _prune_failure_reconcile(now: float) -> None:
    """裁剪失败对账冷却表（兼容旧调用点；锁内实现见 ``_prune_failure_reconcile_locked``）。"""
    with _FAILURE_RECONCILE_LOCK:
        _prune_failure_reconcile_locked(now)


def _reconcile_target(provider: str, owner: str, repo: str, webhook_url: str):
    """解析对账所需的上游入口：``(cfg, find_fn, webhook_url)``；不可对账返回 None。

    CS1-01：把「平台卡读取 / webhook 地址回退」从编排函数里拆出来，主函数只做三态编排。
    """
    from src.domains.mgmt.user.repo_manager import get_hosting_provider_config

    cfg = get_hosting_provider_config(provider) or {}
    find_fn = cfg.get("find_webhook")
    if not callable(find_fn):
        return None
    if not webhook_url:
        from src.domains.mgmt.user.db import (
            _rebuild_webhook_url_for_provider, get_webhook_url,
        )

        _authority = get_webhook_url()
        if not _authority:
            return None
        webhook_url = _rebuild_webhook_url_for_provider(_authority, provider)
    return cfg, find_fn, webhook_url


def _reconcile_reason(reason: str) -> str:
    _reason = str(reason or "")[:_ERR_TEXT_MAX]
    return f"；失败原因: {_reason}" if _reason else ""


def _audit_reconcile_outcome(action: str, rk: str, provider: str = "",
                             hook_id: int = 0, reason: str = "") -> None:
    """对账结论审计（P2-1 复审：unknown / skipped_no_token 此前没有任何留痕）。

    只有 ``reused`` / ``missing`` 会改库，但「没能判定」同样要能复盘：事故复盘时
    要区分「上游确认无」和「压根没查成」——两者对凭据去留的结论完全相反。
    """
    try:
        _audit_webhook_event("webhook.failure_reconcile", {
            "repo_key": rk, "provider": provider, "action": action,
            "webhook_id": int(hook_id or 0),
            "reason": str(reason or "")[:_ERR_TEXT_MAX],
        })
    except Exception as _e:  # noqa: BLE001 - 审计失败不改对账结论
        log.warning(f"webhook reconcile audit failed ({rk}/{action}): {_e}")


def _apply_reconcile_missing(rk: str, owner: str, repo: str, provider: str,
                             reason: str) -> None:
    """确认无：只清 hook id，密钥保留为可恢复副本（CS1-01 拆出的落库/审计分支）。

    CS5-16：对账只改**已注册**的托管行。未注册仓本来就没有 hook 记录可清，
    ``add_managed_repo`` 会给它 INSERT 一行主表记录，把 ``managed_repo_exists``
    从 False 变成 True —— 短路 Issue #671 未注册仓自愈、绕过 bind bot-token 的
    404 守卫。未注册仓的诊断只走 ``upsert_host_status``（失败台账表）。
    """
    from src.domains.mgmt.user.db import (
        add_managed_repo, managed_repo_exists, upsert_host_status,
    )

    if managed_repo_exists(rk):
        add_managed_repo(rk, owner, repo, webhook_id=0,
                         dev_scene=None, bot_username=None)
    upsert_host_status(
        rk, "webhook_missing", "webhook_reconcile_missing",
        "上游确认无匹配 webhook，已清除本地 hook id（webhook_secret 保留为可恢复副本）"
        f"{_reconcile_reason(reason)}")
    _audit_webhook_event("webhook.failure_reconcile", {
        "repo_key": rk, "provider": provider, "action": "missing",
    })


def _restore_reconcile_secret(cfg: dict, rk: str, token: str, owner: str, repo: str,
                              hook_id: int) -> str:
    """命中复用时的上游密钥回读（v5 方言能回读 password；读不到保持空，不伪造）。"""
    try:
        from src.domains.mgmt.user.db import get_webhook_secret

        _reader = cfg.get("read_webhook_password")
        if callable(_reader) and not (get_webhook_secret(rk) or ""):
            _up = _reader(token, owner, repo, hook_id)
            if isinstance(_up, str) and _up:
                return _up
    except Exception as _re:  # noqa: BLE001 - 回读失败不阻断复用
        log.warning(f"webhook failure reconcile: read upstream secret failed ({rk}): {_re}")
    return ""


def _apply_reconcile_hit(rk: str, owner: str, repo: str, provider: str, hook_id: int,
                         reason: str, secret_restored: str) -> None:
    """命中：写回 hook id 落 ``webhook_pending``（复用待确认），凭据不丢。

    CS5-16：与 ``_apply_reconcile_missing`` 同一约束——未注册仓不写主表
    （``add_managed_repo`` 的 INSERT 会把 ``managed_repo_exists`` 从 False 变 True，
    短路 #671 自愈与 bind bot-token 的 404 守卫）。命中结论只进失败台账与审计。
    """
    from src.domains.mgmt.user.db import (
        add_managed_repo, managed_repo_exists, upsert_host_status,
    )

    _registered = managed_repo_exists(rk)
    if _registered:
        # Issue #7632：三列一起走保留哨兵——对账复用不得把 dev_scene /
        # bot_username 顺手清空（与失败兜底同一约束）。
        add_managed_repo(rk, owner, repo, webhook_id=hook_id,
                         webhook_secret=secret_restored,
                         dev_scene=None, bot_username=None)
    upsert_host_status(
        rk, PENDING_STATUS, "webhook_reconcile",
        f"上游 webhook 仍存在（id={hook_id}），已复用本地记录"
        f"{'，已从上游回读验签密钥' if secret_restored else ''}"
        f"{_reconcile_reason(reason)}")
    _audit_webhook_event("webhook.failure_reconcile", {
        "repo_key": rk, "provider": provider, "action": "reused",
        "webhook_id": hook_id, "secret_restored": bool(secret_restored),
        "registered": _registered,
    })


def reconcile_after_host_failure(repo_key: str, *, token: str = "", owner: str = "",
                                 repo: str = "", webhook_url: str = "",
                                 reason: str = "", cool_unknown: bool = False) -> dict:
    """托管/修复失败出口的一次上游对账（Issue #7632）。

    失败不得清凭据——本地与上游是否一致由这次对账给出结论：

    ``find_webhook`` 三态契约：返回 id = 命中；返回 None = 已读到完整 hooks
    列表且确认无匹配（**空列表同样算确认无**）；抛出异常 = 无法判定
    （401/403/网络失败/重试耗尽）。

    - 命中：写回 hook_id（复用，secret 保留库内值），host_status 落
      ``webhook_pending``（复用待确认），error 带本次失败的可读原因；
    - 确认无：只清 webhook_id、secret 留作可恢复副本，落 ``webhook_missing``；
    - 无法判定：凭据与已有失败态一律保留，返回 ``unknown``。

    ``token`` 为空或平台卡无 ``find_webhook`` 时无法对账（返回
    ``skipped_no_token``，同样不动任何状态）。

    返回 ``{"repo_key", "action", "webhook_id"}``，``action`` ∈
    ``reused / missing / unknown / cooled / skipped_no_token``。
    """
    from src.kernel.repo_key import parse_repo_key, to_repo_key

    rk = to_repo_key(repo_key) or str(repo_key or "")
    _skip = {"repo_key": rk, "action": "skipped_no_token", "webhook_id": 0}
    if not rk or not token:
        _audit_reconcile_outcome("skipped_no_token", rk, reason="no_token_or_repo_key")
        return _skip
    _prov, _rk_owner, _rk_repo = parse_repo_key(rk)
    owner = owner or _rk_owner
    repo = repo or _rk_repo
    now = time.time()
    # CS7-10：判定与占位在同一把锁内完成；拿不到即冷却，不再碰上游。
    if not _acquire_reconcile_slot(rk, now):
        return {"repo_key": rk, "action": "cooled", "webhook_id": 0}
    try:
        _target = _reconcile_target(_prov, owner, repo, webhook_url)
    except Exception as e:  # noqa: BLE001 - 配置读取失败=无法判定，归还占位后不动状态
        log.warning(f"webhook failure reconcile: resolve target failed ({rk}): {e}")
        _target = None
    if not _target:
        _release_reconcile_slot(rk, now)
        _audit_reconcile_outcome("skipped_no_token", rk, _prov,
                                 reason="reconcile_target_unresolved")
        return _skip
    _cfg, _find_fn, _url = _target
    try:
        _found = _find_fn(token, owner, repo, _url)
    except Exception as e:  # noqa: BLE001 - 查询失败≠不存在：不猜、不清、不改状态
        log.warning(f"webhook failure reconcile: query failed ({rk}): {e}")
        _record_outcome(_prov, "reconcile_unknown")
        _audit_reconcile_outcome("unknown", rk, _prov, reason=str(e))
        if cool_unknown:
            # Issue #7632 复审：unknown 也要进冷却窗口，否则人工连点每次都会再打上游
            # （事故现场 8 分钟连点 15 次）。多令牌重试由 _reconcile_after_failed_build
            # 逐把尝试并在循环收尾统一记冷却，单令牌路径（本参数）直接记。
            _mark_failure_reconcile(rk, now)
        else:
            _release_reconcile_slot(rk, now)
        return {"repo_key": rk, "action": "unknown", "webhook_id": 0}
    try:
        if _found is None:
            # 契约：None 只表示读到了完整 hooks 列表且确认无匹配。
            _apply_reconcile_missing(rk, owner, repo, _prov, reason)
            _record_outcome(_prov, "reconcile_missing")
            _mark_failure_reconcile(rk, now)
            return {"repo_key": rk, "action": "missing", "webhook_id": 0}
        _hook_id = int(_found)
        if _hook_id <= 0:
            raise ValueError(f"find_webhook returned non-positive id: {_found!r}")
        _secret_restored = _restore_reconcile_secret(_cfg, rk, token, owner, repo, _hook_id)
        _apply_reconcile_hit(rk, owner, repo, _prov, _hook_id, reason, _secret_restored)
        _record_outcome(_prov, "reconcile_reused")
        _mark_failure_reconcile(rk, now)
        return {"repo_key": rk, "action": "reused", "webhook_id": _hook_id}
    except Exception as e:  # noqa: BLE001 - 对账落库失败不影响调用方的失败响应
        log.warning(f"webhook failure reconcile: apply failed ({rk}): {e}")
        _audit_reconcile_outcome("unknown", rk, _prov, reason=f"apply_failed: {e}")
        _release_reconcile_slot(rk, now)
        return {"repo_key": rk, "action": "unknown", "webhook_id": 0}


def _reconcile_after_failed_build(repo_key: str, owner: str, repo: str,
                                  candidates, webhook_url: str, err) -> str:
    """建 hook 失败后的统一收口（Issue #7632）：只按上游事实决定凭据去留。

    此前三处失败出口都以本地推断（``removed`` / 删除接口返回 404）为依据直接
    清空本地 hook 记录，于是「上游仍有一条同 URL hook（重建时 422）、本地却被
    清空」这种发散每轮都会复现。本函数把结论交给一次 find_webhook：

    - 命中 → 复用写回 hook id，落 ``webhook_pending``（凭据不丢）；
    - 确认无 → 只清 hook id，密钥保留为可恢复副本；
    - 无法判定 / 无可用令牌 → **不动任何凭据**，只保留调用方已落的失败态。

    无条件返回 ``reused / missing / unknown / cooled / skipped_no_token`` 之一
    （CS2-05：注释此前写「unverified」，与动作集不符）。
    """
    tokens: list[str] = []
    if isinstance(candidates, str):
        tokens = [candidates.strip()] if candidates.strip() else []
    else:
        for _item in candidates or []:
            if isinstance(_item, str) and _item.strip():
                tokens.append(_item.strip())
            elif isinstance(_item, (tuple, list)) and len(_item) == 2 and _item[1]:
                tokens.append(str(_item[1]).strip())
    if not tokens:
        return "skipped_no_token"
    # 建 hook 刚刚可能就是因为第一把令牌无 hooks 权限而失败，对账必须换令牌再试：
    # 逐把调用，拿到明确结论（reused / missing）即停；全是 unknown 则返回 unknown。
    _last = "skipped_no_token"
    for _tok in tokens:
        if not _tok:
            continue
        out = reconcile_after_host_failure(
            repo_key, token=_tok, owner=owner, repo=repo,
            webhook_url=webhook_url or "", reason=str(err)[:_ERR_TEXT_MAX])
        _action = str(out.get("action") or "")
        _last = _action or _last
        if _action in ("reused", "missing"):
            return _action
        # cooled：同仓刚对账过，换令牌也不会改变结论，直接返回
        if _action == "cooled":
            return _action
    if _last == "unknown":
        # 所有令牌都无法判定：整轮结束后记一次冷却（不在单令牌里记，否则第二把
        # 令牌会被刚写入的冷却挡掉，跨令牌重试就失效了）。
        _mark_failure_reconcile(repo_key)
    return _last


# ===== 3) GitHub ping 校验 =====

def _delivery_ok(delivery: dict) -> bool:
    """投递是否 2xx（GitHub 给 `status` 文案 + `status_code` 数字，两者都可能缺）。"""
    if not isinstance(delivery, dict):
        return False
    code = delivery.get("status_code")
    if isinstance(code, int):
        return 200 <= code < 300
    status = str(delivery.get("status", "") or "").upper()
    return status in ("OK", "200", "201", "202", "204")


def _delivery_time(delivery: dict) -> "datetime | None":
    """投递生成时刻（GitHub `delivered_at`，ISO8601，可能带 `Z`）；取不到返回 None。"""
    raw = str((delivery or {}).get("delivered_at") or "")
    if not raw:
        return None
    try:
        _dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    # CS3-08：上游若给无偏移的 ISO 串会得到 naive datetime，与 timezone-aware 的
    # `_probe_started` 比较会抛 TypeError（探针未捕获 → repair_host 500）。按 UTC 归一，
    # 与 GitHub 契约（`...Z`）同口径；宁可把无时区值当作 UTC，也不炸探测路径。
    return _dt if _dt.tzinfo is not None else _dt.replace(tzinfo=timezone.utc)


#: `delivered_at` 缺失时的基准时刻：早于任何真实探测起始，故永不判为「本次投递」。
_BEFORE_PROBE = datetime.min.replace(tzinfo=timezone.utc)


#: ping 校验三态：ok=上游用库内密钥验签通过；mismatch=拿到非 2xx 投递；
#: unavailable=读不到投递/上游不可达（**不可据此删旧重建**，属边界零防御）
PING_OK, PING_MISMATCH, PING_UNAVAILABLE = "ok", "mismatch", "unavailable"


def probe_github_webhook_ping(api_token: str, owner: str, repo: str, hook_id: int,
                              api_base: str = "", *, attempts: int = _PING_ATTEMPTS,
                              sleep=None) -> str:
    """`github_web` 方言 hook 的一致性探测（三态，见上）。

    只有拿到**明确非 2xx 的投递**才判 `mismatch`（允许调用方重建）；读不到投递、
    上游不可达、超时/限流一律 `unavailable` —— 否则一次网络抖动就会删掉健康 hook。

    「本次」以本机时钟（POST 之前取样）为界：本机时钟明显超前上游时，新投递会被
    判成历史投递 → 返回 `unavailable`（不重建、不产生假健康），属可接受的降级方向。
    """
    if not hook_id or not api_token:
        return PING_UNAVAILABLE
    _sleep = sleep or time.sleep
    import urllib.parse as _up

    from src.domains.mgmt.user.repo_manager import _GITHUB_API_BASE, _github_req

    hook_url = (f"{api_base or _GITHUB_API_BASE}/repos/{owner}/"
                f"{_up.quote(repo, safe='')}/hooks/{int(hook_id)}")
    log.info(f"webhook ping probe: POST {owner}/{repo}#{hook_id}/pings")
    # 本次探测的起始时刻：只认此**之后**生成的 ping 投递（复审 R1）。
    _probe_started = datetime.now(timezone.utc)
    try:
        _github_req("POST", f"{hook_url}/pings", api_token)
    except Exception as e:  # noqa: BLE001 - 打不出 ping = 不可用，不是不一致
        log.warning(f"webhook ping probe failed {owner}/{repo}#{hook_id}: {e}")
        return PING_UNAVAILABLE
    # GitHub 投递异步生成：轮询若干次，**只认本次 ping 事件**。
    # 其它历史投递（push/issues 的 2xx）不能当成本次 ping 通过（假健康方向相反）。
    _saw_ping = False
    for _attempt in range(max(1, int(attempts))):
        try:
            deliveries = _github_req(
                "GET", f"{hook_url}/deliveries?per_page={_DELIVERY_PAGE_SIZE}", api_token)
        except Exception as e:  # noqa: BLE001 - 读失败 = 不可用
            log.warning(f"webhook ping probe: read deliveries failed {owner}/{repo}#{hook_id}: {e}")
            deliveries = []
        if isinstance(deliveries, list):
            _pings = [d for d in deliveries
                      if isinstance(d, dict) and str(d.get("event") or "").lower() == "ping"]
            # C2：成功路径也要留调用痕迹（method/attempt/条数/状态码，不含 token/secret）
            log.info(f"webhook ping probe: GET deliveries {owner}/{repo}#{hook_id} "
                     f"attempt={_attempt + 1}/{attempts} deliveries={len(deliveries)} "
                     f"ping_events={len(_pings)} statuses="
                     f"{[d.get('status_code') for d in _pings[:3] if isinstance(d, dict)]}")
            if _pings:
                _saw_ping = True
                # 复审 R1：历史 ping（上一轮探测留在窗口内的 2xx）不能证明本次一致。
                # 只保留本次探测起始后生成的投递，再取其中**最新一条**判定。
                _fresh = [d for d in _pings
                          if (_delivery_time(d) or _BEFORE_PROBE) >= _probe_started]
                _fresh.sort(key=lambda d: _delivery_time(d), reverse=True)
                log.info(f"webhook ping probe: fresh ping deliveries={len(_fresh)} "
                         f"{owner}/{repo}#{hook_id}")
                if _fresh:
                    if _delivery_ok(_fresh[0]):
                        return PING_OK
                    log.warning(
                        f"webhook ping probe: latest ping delivery non-2xx "
                        f"status_code={_fresh[0].get('status_code')} {owner}/{repo}#{hook_id}")
                    return PING_MISMATCH
        if _attempt + 1 < max(1, int(attempts)):
            _sleep(_PING_POLL_INTERVAL_SEC)
    if _saw_ping:
        # 只有历史 ping（窗口里的旧投递）→ 无法归属到本次探测，按不可用处理：
        # 既不判健康，也不据此删旧重建（复审 R1）。
        log.warning(f"webhook ping probe: only stale ping deliveries after {attempts} "
                    f"attempt(s), cannot attribute {owner}/{repo}#{hook_id}")
        return PING_UNAVAILABLE
    log.warning(f"webhook ping probe: no ping delivery yet, cannot judge "
                f"{owner}/{repo}#{hook_id}")
    return PING_UNAVAILABLE


# ===== 1) 存量对齐 =====

def _iso_before(seconds: float = 0, days: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds, days=days)).isoformat()


def _default_token_candidates(repo_key: str) -> list[tuple[str, str]]:
    """存量重建的令牌候选（按 admin 概率排序），返回 ``[(source, token), ...]``。

    顺序：托管人个人令牌 → 平台 webhook token 列（历史 admin OAuth token）→
    rc ``webhook`` 行 → 仓库级 bot → 全局 bot。

    Issue #5374 复审：只按 host_user_id → bot 两级取时，生产上大量 GitHub 仓
    （host_user_id=0）只能拿 bot token，而 GitHub 用 bot 建 hook 被伪 404（#4787），
    整批落 webhook_pending 永不收敛。S82 之后平台列虽已冻结，历史行的 admin token
    仍可能只留在这里，因此必须作为候选；rc ``webhook`` 同理（早期主体写入口）。
    bot 仍保留在末位：部分仓确实用 bot 建 hook（path A 语义）。
    """
    out: list[tuple[str, str]] = []

    def _add(source: str, tok) -> None:
        tok = str(tok or "")
        if tok and all(tok != t for _, t in out):
            out.append((source, tok))

    try:
        from src.domains.mgmt.user.db import get_host_user_id

        uid = str(get_host_user_id(repo_key) or "")
        if uid and uid not in ("0", "None"):
            from src.domains.mgmt.public import get_grape_account_by_id
            from src.api.deps import get_user_token_for_repo

            acc = get_grape_account_by_id(uid)
            if acc:
                _add("host_user", get_user_token_for_repo(
                    repo_key, str(acc.get("username") or ""), user_id=uid))
    except Exception as e:  # noqa: BLE001 - 用户令牌不可用继续回落
        log.warning(f"webhook alignment: host user token lookup failed ({repo_key}): {e}")
    try:
        from src.domains.mgmt.user.db import get_platform_webhook_token

        _add("platform_column", get_platform_webhook_token(repo_key))
    except Exception as e:  # noqa: BLE001
        log.warning(f"webhook alignment: platform column lookup failed ({repo_key}): {e}")
    try:
        from src.domains.insight import public as _insight_public
        from src.domains.mgmt.user.db import _decrypt_repo_secret

        # rc 行写入时 N3 加密（`_upsert_repo_credential`），public 读接口明确「未解密」；
        # 直接当令牌用会把密文送去鉴权 → 建/删 hook 必失败、该仓恒 pending。
        _rc_val = _insight_public.repo_credential_value(repo_key, "webhook") or ""
        if _rc_val:
            try:
                _rc_val = _decrypt_repo_secret(_rc_val)
            except Exception as e:  # noqa: BLE001 - 解不开必须丢弃候选，不得 fail-open
                # F1（架构守护 Critical）：rc 写侧是 N3 信封，解不开（密钥环缺 kid/坏信封）
                # 时若沿用密文，候选链会把它当令牌放进 `Authorization` 发给上游 → 401，
                # 该仓恒 webhook_pending；与 `get_platform_webhook_token` 的 fail-closed
                # 口径一致：跳过该候选并告警（不含值）。
                log.warning(f"webhook alignment: rc secret unusable (decrypt failed) "
                            f"({repo_key}): {type(e).__name__}")
                _rc_val = ""
        _add("repo_credential", _rc_val)
    except Exception as e:  # noqa: BLE001
        log.warning(f"webhook alignment: rc webhook lookup failed ({repo_key}): {e}")
    try:
        from src.domains.mgmt.user.db import get_repo_bot_token_no_global

        _add("repo_bot", get_repo_bot_token_no_global(repo_key))
    except Exception as e:  # noqa: BLE001 - 读失败继续尝试全局 bot
        log.warning(f"webhook alignment: repo bot token lookup failed ({repo_key}): {e}")
    try:
        from src.domains.mgmt.user.repo_manager import get_hosting_provider_config
        from src.kernel.repo_key import parse_repo_key

        provider, _, _ = parse_repo_key(repo_key)
        _add("global_bot",
             (get_hosting_provider_config(provider) or {}).get("bot_token"))
    except Exception as e:  # noqa: BLE001
        log.warning(f"webhook alignment: global bot token lookup failed ({repo_key}): {e}")
    return out


def candidates_with_caller_token(repo_key: str, token: str) -> list[tuple[str, str]]:
    """调用方令牌置顶的候选链：其后接默认候选链（同令牌去重）。

    调用方令牌只表达「这次操作的人也想试一次」，不代表该仓已有 admin 身份：
    平台管理员代他人仓重建时，其个人令牌未必是仓库 admin，仍须回落到库内托管人
    令牌；反之在有托管人的仓里，默认链首位就是托管人，也没有被遮蔽的理由。
    """
    out: list[tuple[str, str]] = []
    _tok = str(token or "")
    if _tok:
        out.append(("resolver", _tok))
    for source, cand in _default_token_candidates(repo_key):
        if _tok and cand == _tok:
            continue
        out.append((str(source), str(cand)))
    return out


def _paged_scan(sql: str, params: tuple = (), page_size: int = _PAGED_SCAN_SIZE) -> list[tuple]:
    """分页扫描（短锁）：每页只持 db_lock 取一页，锁内不做全表 fetchall。

    A7 门禁口径（`check_async_blocking.py`）：`with db_lock` 块内出现
    fetchall/fetchmany/executemany 即报「长扫描持锁」。这里锁内只用 fetchone
    逐行取一页（≤page_size），锁外做解析与网络动作，把持锁时间压到单页。
    """
    from src.domains.mgmt.user.db import db, db_lock

    out: list[tuple] = []
    last_key = ""
    while True:
        _sql = sql + (" AND repo_key > ?" if last_key else "") + " ORDER BY repo_key LIMIT ?"
        _args = tuple(params) + ((last_key, page_size) if last_key else (page_size,))
        with db_lock:
            c = db.cursor()
            c.execute(_sql, _args)
            page: list[tuple] = []
            while True:
                row = c.fetchone()
                if not row:
                    break
                page.append(tuple(row))
        if not page:
            break
        out.extend(page)
        last_key = str(page[-1][0] or "")
        if len(page) < page_size or not last_key:
            break
    return out


def _owner_mode_rows(providers: set[str] | None = None) -> list[dict]:
    """挑出「owner 模式 + 已有 hook + webhook_secret 为空」的已托管仓。

    owner 模式判定与路由层同源（`repo_manager.owner_webhook_mode`）：`github_web`
    方言恒 owner；其余方言按「无全局 bot token → 路径 B」判定。
    """
    from src.domains.mgmt.user.repo_manager import (
        get_hosting_provider_config,
        owner_webhook_mode,
        resolve_use_path_b,
    )
    from src.domains.mgmt.user.host_status import TERMINAL
    from src.kernel.repo_key import parse_repo_key

    # Issue #5374 复审：失败分支会把 webhook_id 清 0（旧 hook 已删），若只按
    # webhook_id>0 选，该仓下一轮不再被选中 → 永远停在 pending。pending 行一并纳入。
    # 但终态（admin_required / repo_moved / repo_deleted / credential_denied）不得再进
    # 重试队列——否则持续占满有限批（limit）头部、饿死后面真正待迁的仓。
    _terminal_ph = ",".join("?" for _ in TERMINAL)
    raw = _paged_scan(
        "SELECT repo_key, webhook_id, host_status FROM managed_repos "
        "WHERE (COALESCE(webhook_id, 0) > 0 OR COALESCE(host_status, '') = ?) "
        "AND COALESCE(host_status, '') NOT IN (" + _terminal_ph + ") "
        "AND COALESCE(webhook_secret, '') = ''",
        (PENDING_STATUS, *TERMINAL))
    _pending_rows: list[dict] = []
    rows: list[dict] = []
    for repo_key, hook_id, host_status in raw:
        try:
            provider, owner, repo = parse_repo_key(repo_key)
        except Exception as e:  # noqa: BLE001 - 脏 repo_key 跳过，不阻塞整批
            log.warning(f"webhook alignment: parse repo_key failed ({repo_key}): {e}")
            continue
        if providers and provider not in providers:
            continue
        try:
            cfg = get_hosting_provider_config(provider)
        except Exception as e:  # noqa: BLE001 - 未知平台卡跳过
            log.warning(f"webhook alignment: provider config failed ({provider}): {e}")
            continue
        if not owner_webhook_mode(cfg, resolve_use_path_b(cfg, cfg.get("bot_token") or "")):
            # 路径 A：hook 密码由方言 bot token 承担，没有「随机密钥」概念
            continue
        _row = {"repo_key": repo_key, "provider": provider, "owner": owner,
                "repo": repo, "hook_id": int(hook_id or 0), "cfg": cfg}
        if host_status == PENDING_STATUS:
            # 待重试的失败仓放队尾：先推进尚未尝试的仓，失败仓不阻塞队列头
            _pending_rows.append(_row)
        else:
            rows.append(_row)
    return rows + _pending_rows


def clear_path_a_stale_secrets(*, providers: set[str] | None = None, apply: bool = True,
                               rows_provider=None, legacy_clear: bool = False) -> dict:
    """清掉 path A（非 owner 模式）仓的 ``webhook_secret`` 残留。

    Issue #5374 复审：切读后 secret 优先，path A 仓的 hook 密码其实是方言 token，
    残留 secret 会让验签落到旧随机值 → 403；而 align 只选 owner 模式、reconcile 的
    rebuild 对非 owner 直接 raise，这批仓没有任何自愈路径。这里只做「清 secret」
    （不动 hook、不重建），幂等且无网络调用。

    2026-12-19（无灰度）语义变更：**路径 A 也合法持有随机密钥**（它是验签单一真源），
    「有 secret 就是残留」的判据已被推翻 → 默认不再清理任何行（``legacy_clear=False``），
    仅保留历史行为用于紧急排查（显式 ``legacy_clear=True``，且仍豁免迁移保护平台）。

    返回 ``{"total", "cleared", "skipped", "items"}``；`apply=False` 只盘点。
    """
    if not legacy_clear:
        # 新口径：path A 的随机密钥必须保留；本任务不再是自愈手段（改由轮换引擎重建）。
        # 直接早退，不做全表扫描/列表构造——该阶段仍挂在 15min 调度里。
        return {"total": 0, "cleared": 0, "skipped": 0, "items": [],
                "disabled": True, "reason": "legacy_clear_disabled"}
    from src.domains.mgmt.user.db import clear_managed_repo_webhook_secret
    from src.domains.mgmt.user.repo_manager import (
        get_hosting_provider_config,
        owner_webhook_mode,
        resolve_use_path_b,
    )
    from src.domains.mgmt.vcs.factory import webhook_secret_migration_protected
    from src.kernel.repo_key import parse_repo_key

    if rows_provider is not None:
        rows = rows_provider()
    else:
        rows = [{"repo_key": r[0]} for r in _paged_scan(
            "SELECT repo_key FROM managed_repos WHERE COALESCE(webhook_secret, '') <> ''")]
    summary = {"total": len(rows), "cleared": 0, "skipped": 0, "items": []}
    for row in rows:
        repo_key = str(row.get("repo_key") or "")
        if not repo_key:
            summary["skipped"] += 1
            continue
        try:
            provider, _, _ = parse_repo_key(repo_key)
            if providers and provider not in providers:
                summary["skipped"] += 1
                continue
            cfg = get_hosting_provider_config(provider)
            if webhook_secret_migration_protected(provider) or owner_webhook_mode(
                    cfg, resolve_use_path_b(cfg, cfg.get("bot_token") or "")):
                # 迁移保护（版本无关：vcs 层 webhook_secret_migration_protected 硬编码
                # gitcode，新旧进程判定一致，可在切开关**之前**独立部署）或 owner 模式
                # （含 webhook_path_b 的 gitlab_v4 / 迁移后 gitcode）：secret 是唯一真源，必须保留。
                summary["skipped"] += 1
                continue
        except Exception as e:  # noqa: BLE001 - 判不了就跳过，绝不误清
            summary["skipped"] += 1
            log.warning(f"webhook stale-secret: mode resolve failed ({repo_key}): {e}")
            continue
        if not apply:
            summary["items"].append({"repo_key": repo_key, "action": "pending-clear"})
            continue
        if clear_managed_repo_webhook_secret(repo_key):
            summary["cleared"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "cleared"})
            _record_outcome(provider, "cleared")
            _audit_webhook_event("webhook.stale_clear", {
                "repo_key": repo_key, "provider": provider, "action": "cleared",
            })
            log.info(f"webhook stale-secret: cleared path-A webhook_secret for {repo_key}")
        else:
            summary["skipped"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "clear-failed"})
    return summary


def _candidate_tokens(resolver, repo_key: str) -> list[tuple[str, str]]:
    """把 resolver 的返回值归一成 ``[(source, token)]``（兼容 str / list / 默认候选）。"""
    try:
        val = resolver(repo_key)
    except Exception as e:  # noqa: BLE001 - 取令牌失败按无候选处理（外层记 pending）
        log.warning(f"webhook alignment: token resolver failed ({repo_key}): {e}")
        return []
    if isinstance(val, str):
        return [("resolver", val)] if val else []
    out: list[tuple[str, str]] = []
    for item in (val or []):
        if isinstance(item, str) and item:
            out.append(("resolver", item))
        elif isinstance(item, (tuple, list)) and len(item) == 2 and item[1]:
            out.append((str(item[0]), str(item[1])))
    return out


def _align_one(row: dict, authority: str, resolver) -> dict:
    """单仓对齐（CS1-01：从 `align_webhook_secrets` 拆出的「一个仓」的处理）。

    成功返回 ``action="aligned"``（带 ``hook_id`` / ``old_hook_id`` / ``token_source``）；
    任一步骤失败返回 ``action=PENDING_STATUS``（带 ``error``）。失败后**不再清零本地
    hook 记录**（Issue #7632）：凭据去留由 ``_reconcile_after_failed_build`` 的上游对账
    决定——命中复用、确认无才清 id、无法判定保留现状。
    本函数**不抛错、不记账**——汇总、指标与审计由调用方按 action 统一落，
    这样分支可单独驱动，也不会因为某个仓失败中断整批。
    """
    from src.domains.mgmt.user.db import (
        _rebuild_webhook_url_for_provider,
        add_managed_repo,
        clear_managed_repo_webhook_token,
        set_host_status,
    )
    from src.domains.mgmt.user.repo_manager import (
        build_repo_webhook_with_candidates,
    )

    repo_key = row["repo_key"]
    _hook_id = 0
    # Issue #7632 CS6-01：对账要用这四项，必须在进入 try 之前绑定。否则
    # `_url` 重建（平台卡缺 webhook_path）或候选令牌解析先抛时，except 里的
    # `_reconcile_after_failed_build(...)` 会撞 UnboundLocalError 逃出本函数，
    # 把「单仓失败隔离」变成「整批中断」（调用方 for 循环没有逐仓 try）。
    _owner = str(row.get("owner") or "")
    _repo = str(row.get("repo") or "")
    _url = ""
    _candidates: list = []
    try:
        cfg = row["cfg"]
        _owner = row["owner"]
        _repo = row["repo"]
        _hook_id = int(row.get("hook_id") or 0)
        _url = _rebuild_webhook_url_for_provider(authority, row["provider"])
        # 候选令牌逐个尝试（托管人 → 平台列 → rc webhook → bot）：历史仓的
        # admin token 可能只落在其中一路，只试第一个会让整批落 pending。
        _candidates = _candidate_tokens(resolver, repo_key)
        if _github_without_admin(repo_key, cfg, _candidates):
            # Issue #7037：GitHub 无托管人且无 admin 令牌 → 建 hook 必然 404。
            # 落终态「需管理员授权」并移出重试队列，不再尝试 bot token。
            set_host_status(repo_key, ADMIN_REQUIRED_STATUS, ADMIN_REQUIRED_STEP,
                            "repository admin authorization required")
            log.info(f"webhook alignment: {repo_key} admin authorization required")
            return {"repo_key": repo_key, "action": ADMIN_REQUIRED_STATUS,
                    "provider": row["provider"], "old_hook_id": _hook_id}
        if not _candidates:
            raise WebhookAlignError(WEBHOOK_NO_CREDENTIAL,
                                    "no credential available (owner admin required)")
        from src.kernel.otel import feature_span as _fs
        with _fs("webhook.alignment.repo",
                 {"repo_key": repo_key, "provider": row["provider"],
                  "hook_id": _hook_id, "action": "align"}):
            _built = build_repo_webhook_with_candidates(
                cfg, repo_key, _owner, _repo, _url, _hook_id, _candidates)
        new_id, secret = _built["hook_id"], _built["secret"]
        _src_used = _built["token_source"]
        log.info(f"webhook alignment: {repo_key} built with token source={_src_used}")
        add_managed_repo(repo_key, _owner, _repo, webhook_id=new_id,
                         webhook_secret=secret, webhook_url=_url,
                         dev_scene=None, bot_username=None)
        # add_managed_repo 对空值是「保留已存值」→ 平台令牌列必须显式清
        clear_managed_repo_webhook_token(repo_key, row["provider"])
        set_host_status(repo_key, "")
        log.info(f"webhook alignment: aligned {repo_key} hook={new_id}")
        return {"repo_key": repo_key, "action": "aligned", "provider": row["provider"],
                "hook_id": new_id, "old_hook_id": _hook_id, "token_source": _src_used}
    except Exception as e:  # noqa: BLE001 - 单仓失败隔离，绝不阻塞其余仓
        # Issue #7632：这里不再据 `_removed` 直接清凭据。
        # 删旧返回 404 只说明「我们记的那个 id 不在了」，不等于上游没有同 URL
        # 的 hook（重建时 422「同 URL 已存在」正是这种形态）；无证据就清空会
        # 造成「本地无记录、上游仍在」的永久发散。凭据去留统一由下方对账决定。
        # Issue #7037 D4：上游 404 能归入四类结果语义时落对应终态，
        # 不再统一当「待重试」写入原始 404 文本（日志同样只写结果语义）。
        _terminal = {}
        try:
            from src.domains.mgmt.user.upstream_error import (
                classify_repo_failure, upstream_status_code,
            )
            # 只对 404 归类：GitHub 对「无权限」回伪 404，重试必然失败；403 在
            # GitCode/Gitee/GitLab 上可能是一次可恢复的临时权限失败，保持原重试口径。
            _code = upstream_status_code(e)
            if _code == 404:
                _terminal = classify_repo_failure(_code, str(e))
        except Exception:  # noqa: BLE001 - 分类失败回落 pending
            _terminal = {}
        if _terminal:
            log.warning(f"webhook alignment: {repo_key} terminal "
                        f"result={_terminal['result']} ({_terminal['message']})")
        else:
            log.warning(f"webhook alignment: {repo_key} pending ({e})")
        try:
            if _terminal:
                set_host_status(repo_key, _terminal["host_status"],
                                "webhook_" + _terminal["result"],
                                _terminal["message"])
            else:
                set_host_status(repo_key, PENDING_STATUS, PENDING_STEP,
                                str(e)[:_ERR_TEXT_MAX])
        except Exception as _se:  # noqa: BLE001 - 状态落库失败不影响其余仓
            log.warning(f"webhook alignment: mark pending failed ({repo_key}): {_se}")
        # Issue #7632：失败后一次上游对账——命中复用写回、确认无才清 id、
        # 无法判定则保留现有凭据与失败态（结论会覆盖上面的通用 pending）。
        # 终态（仓库已删除/迁移/无管理员）是仓库级结论，不再用 hook 级对账覆盖它。
        if not _terminal:
            _reconcile_action = _reconcile_after_failed_build(
                repo_key, _owner, _repo, _candidates, _url, e)
            if _reconcile_action:
                log.info(f"webhook alignment: {repo_key} failure reconcile={_reconcile_action}")
        return {"repo_key": repo_key,
                "action": (_terminal["host_status"] if _terminal else PENDING_STATUS),
                "provider": row["provider"], "old_hook_id": _hook_id,
                **({"result": _terminal["result"]} if _terminal else {}),
                "error": str(e)[:_ERR_TEXT_MAX]}


def align_webhook_secrets(*, providers: set[str] | None = None, apply: bool = True,
                          limit: int | None = None,
                          token_resolver=None, webhook_url: str = "",
                          rows_provider=None) -> dict:
    """存量对齐任务：逐仓把错位 hook 收敛到「库内密钥 == 上游密钥」。

    `apply=False` 只做盘点（返回待对齐清单，不改任何状态），便于灰度前后核对。
    `limit` 限定本轮最多处理的仓数（按 `_owner_mode_rows` 扫描顺序截断）——GitCode
    随机密钥迁移要逐批重建存量仓，一轮全量会撞分布式锁 TTL / 上游 429；分批推进由
    调度侧注入 `WEBHOOK_ALIGN_BATCH`。
    单仓任一步骤失败 → 记 `webhook_pending` 后继续下一个仓，绝不整批中断。
    返回 `{"total", "aligned", "pending", "skipped", "admin_required", "terminal",
    "items": [...]}`：`items` 每项为 `{repo_key, action, ...}`，`action` 取
    `aligned` / `pending` / 具体终态（`admin_required` / `repo_moved` /
    `repo_deleted` / `credential_denied`）/ `pending-align`（`apply=False` 盘点）。
    `admin_required` 与 `terminal` 分列计数，其余终态不折进任何一个「还债」桶。
    """
    from src.domains.mgmt.user.db import get_webhook_url

    rows = rows_provider() if rows_provider else _owner_mode_rows(providers)
    if limit is not None and limit > 0:
        rows = rows[:limit]
    summary = {"total": len(rows), "aligned": 0, "pending": 0, "skipped": 0,
               "admin_required": 0, "terminal": 0, "items": []}
    if not rows:
        return summary

    _authority = webhook_url or get_webhook_url()
    if not _authority:
        log.warning("webhook alignment: webhook_url not configured, skip entire batch")
        summary["skipped"] = len(rows)
        return summary

    resolver = token_resolver or _default_token_candidates
    seen: set[str] = set()
    for row in rows:
        repo_key = row["repo_key"]
        if repo_key in seen:  # 台账/库里同仓多行（异构历史）只处理一次
            summary["skipped"] += 1
            continue
        seen.add(repo_key)
        if not apply:
            summary["items"].append({"repo_key": repo_key, "action": "pending-align"})
            continue
        outcome = _align_one(row, _authority, resolver)
        if outcome["action"] in _TERMINAL_ALIGN_ACTIONS:
            # Issue #7037：终态（需管理员授权 / 已转移改名 / 已删除 / 凭据被拒）——
            # 不计入 pending，不再进入下一轮。
            if outcome["action"] == ADMIN_REQUIRED_STATUS:
                summary["admin_required"] += 1
            else:
                summary["terminal"] += 1
            summary["items"].append({"repo_key": repo_key,
                                     "action": outcome["action"],
                                     **({"result": outcome["result"]}
                                        if outcome.get("result") else {})})
            _record_outcome(outcome["provider"], outcome["action"])
            _audit_webhook_event("webhook.align", {
                "repo_key": repo_key, "provider": outcome["provider"],
                "action": outcome["action"], "old_hook_id": outcome["old_hook_id"]})
        elif outcome["action"] == "aligned":
            summary["aligned"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "aligned",
                                     "webhook_id": outcome["hook_id"]})
            _record_outcome(outcome["provider"], "aligned")
            _audit_webhook_event("webhook.align", {
                "repo_key": repo_key, "provider": outcome["provider"],
                "action": "aligned", "old_hook_id": outcome["old_hook_id"],
                "new_hook_id": outcome["hook_id"],
                "token_source": outcome["token_source"],
            })
        else:
            summary["pending"] += 1
            summary["items"].append({"repo_key": repo_key, "action": PENDING_STATUS,
                                     "error": outcome.get("error", "")})
            _record_outcome(outcome["provider"], "pending")
            _audit_webhook_event("webhook.align", {
                "repo_key": repo_key, "provider": outcome["provider"],
                "action": "pending", "old_hook_id": outcome["old_hook_id"],
                "error": outcome.get("error", ""),
            })
    return summary


# ===== 2) 拒绝台账对账 =====

def recent_signature_rejects(window_sec: float = RECONCILE_WINDOW_SEC) -> list[dict]:
    """读窗口内的**密钥类**拒绝（按 repo_key 聚合，附最后一次时间）。

    Issue #5374 复审 A11：跨域读走 insight 域 public 接口（不直连 insight 库表）；
    读失败**不吞**——调用方必须把失败计入 summary/指标，否则对账空转无人知道。
    """
    from src.domains.insight import public as _insight_public

    return list(_insight_public.webhook_reject_aggregates(
        _iso_before(seconds=window_sec), SIGNATURE_REASONS) or [])

def reconcile_signature_rejects(*, window_sec: float = RECONCILE_WINDOW_SEC,
                                cooldown_sec: float = COOLDOWN_SEC,
                                now: float | None = None, rejects_provider=None,
                                rebuild=None, managed_only: bool = True) -> dict:
    """按拒绝台账对账：密钥类拒绝 → 该仓 rebuild（同仓 1h 冷却）。

    `rebuild(repo_key) -> dict` 由调用方注入（默认 `rebuild_managed_webhook`），
    便于无 VCS 调用的单测与运维一次重放。
    返回 `{"scanned", "rebuilt", "cooled", "skipped", "failed", "items"}`。
    """
    rows = rejects_provider() if rejects_provider else recent_signature_rejects(window_sec)
    now_ts = time.time() if now is None else float(now)
    _now_ts = now_ts
    _cooldowns = _load_cooldowns()
    rebuild_fn = rebuild or rebuild_managed_webhook
    summary = {"scanned": len(rows), "rebuilt": 0, "cooled": 0,
               "skipped": 0, "failed": 0, "items": []}
    for row in rows:
        repo_key = str(row.get("repo_key") or "")
        if not repo_key:
            summary["skipped"] += 1
            continue
        if managed_only and not _is_managed(repo_key):
            # 未托管仓的 403 属「平台没配该仓」，重建无从谈起
            summary["skipped"] += 1
            continue
        terminal = terminal_align_status(repo_key)
        if terminal:
            # Issue #7037：已落终态（需授权/已转移/已删除/凭据被拒），拒绝台账不再
            # 触发重建重试；items 回填命中的那个终态，别把四种原因都说成「需授权」。
            summary["skipped"] += 1
            summary["items"].append({"repo_key": repo_key, "action": terminal})
            continue
        last = _cooldowns.get(repo_key, 0.0)
        if last and (_now_ts - last) < float(cooldown_sec):
            summary["cooled"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "cooled"})
            _record_outcome(str(row.get("provider") or ""), "cooled")
            continue
        try:
            from src.kernel.otel import feature_span as _fs
            with _fs("webhook.reconcile.repo",
                     {"repo_key": repo_key,
                      "reason": str(row.get("reason") or ""), "action": "rebuild"}):
                result = rebuild_fn(repo_key)
            _cooldowns[repo_key] = _now_ts
            _save_cooldowns(_cooldowns)
            summary["rebuilt"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "rebuilt",
                                     "result": result})
            log.info(f"webhook reconcile: rebuilt {repo_key} reason={row.get('reason')}")
        except Exception as e:  # noqa: BLE001 - 单仓失败隔离
            summary["failed"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "failed",
                                     "error": str(e)[:_ERR_TEXT_MAX]})
            log.warning(f"webhook reconcile: rebuild failed {repo_key}: {e}")
            # F3（架构守护规则外 Medium）：失败也写冷却。否则持续不可自愈的仓（典型：
            # 平台侧没有 admin 令牌可用）每 15min 跑完整条候选链，形成 4 次/小时 × N 仓
            # 的上游调用放大，GitHub 限流后反过来拖慢其它仓对齐。冷却与成功同一节流值
            # （`COOLDOWN_SEC`），只影响重试频率，不改任何判定语义。
            _cooldowns[repo_key] = _now_ts
            _save_cooldowns(_cooldowns)
    return summary


#: 对账冷却记录（进程内存即可：任务本身 15min 一次、单实例调度；重启后多重建一次无害）
_COOLDOWNS: dict[str, float] = {}


def _load_cooldowns() -> dict[str, float]:
    return _COOLDOWNS


#: 冷却表上限与保留期：只服务「同仓 1h 不重建」，过期项必须淘汰（CS4-22）
#: TTL 取 24h = 24 倍节流窗口：淘汰只影响「陈旧项是否还留在快照里」，
#: 与重建判定无关（取大只会多留几条无用项，取小会丢正在节流的仓），故无测量依赖（I4）。
_COOLDOWN_MAX = 4096
_COOLDOWN_TTL_SEC = 24 * 3600


def _save_cooldowns(state: dict[str, float]) -> None:
    # 快照后再覆盖：`state` 通常就是 `_COOLDOWNS` 本身，先 clear 会把本轮刚写的冷却一起清掉
    _state = dict(state)
    # 参考时刻取「状态里最新的一条」与墙钟的较大者：生产等于当前时间，注入历史
    # 时间戳的用例也不会被误判过期（淘汰只针对真正陈旧的项）。
    _ref = max([float(v or 0) for v in _state.values()]) if _state else time.time()
    snapshot = {k: v for k, v in _state.items()
                if _ref - float(v or 0) < _COOLDOWN_TTL_SEC}
    if len(snapshot) > _COOLDOWN_MAX:
        # 超上限先丢最旧的（冷却只是节流信号，丢了最多多重建一次）
        snapshot = dict(sorted(snapshot.items(), key=lambda kv: kv[1])[-_COOLDOWN_MAX:])
    _COOLDOWNS.clear()
    _COOLDOWNS.update(snapshot)


def _is_managed(repo_key: str) -> bool:
    try:
        from src.domains.mgmt.user.db import managed_repo_exists

        return bool(managed_repo_exists(repo_key))
    except Exception as e:  # noqa: BLE001 - 判不了就按未托管跳过，绝不误伤
        log.warning(f"webhook reconcile: managed check failed ({repo_key}): {e}")
        return False


def rebuild_managed_webhook(repo_key: str, *, token_resolver=None,
                            webhook_url: str = "", operator: str = "") -> dict:
    """单仓 rebuild：删旧 hook → 用新密钥建 hook → 写库 → 清平台令牌列。

    与 `align_webhook_secrets` 共用同一套动作，区别只在「密钥是否为空」的筛选条件
    （对账场景密钥非空但上游不同值，读回不可见，只能重建）。
    """
    from src.domains.mgmt.user.db import (
        _get_managed_webhook_id,
        add_managed_repo,
        clear_managed_repo_webhook_token,
        get_webhook_url,
        set_host_status,
    )
    from src.domains.mgmt.user.db import _rebuild_webhook_url_for_provider
    from src.domains.mgmt.user.repo_manager import (
        build_repo_webhook_with_candidates,
        get_hosting_provider_config,
        owner_webhook_mode,
        resolve_use_path_b,
    )
    from src.kernel.repo_key import parse_repo_key

    provider, owner, repo = parse_repo_key(repo_key)
    cfg = get_hosting_provider_config(provider)
    if not owner_webhook_mode(cfg, resolve_use_path_b(cfg, cfg.get("bot_token") or "")):
        raise WebhookAlignError(
            WEBHOOK_SECRET_NOT_APPLICABLE,
            "not owner-mode repo (path A webhook secret is the dialect token)")
    authority = webhook_url or get_webhook_url()
    if not authority:
        raise WebhookAlignError(WEBHOOK_URL_NOT_CONFIGURED, "webhook_url not configured")
    url = _rebuild_webhook_url_for_provider(authority, provider)
    old_id = _get_managed_webhook_id(repo_key)
    # F4：对账与对齐同一健壮性——候选逐个尝试（注入单令牌 resolver 时退化为 1 个）
    _resolver = token_resolver or _default_token_candidates
    _candidates = _candidate_tokens(_resolver, repo_key)
    if _github_without_admin(repo_key, cfg, _candidates):
        # Issue #7037：GitHub 无托管人时上游只认仓库 admin，bot token 建 hook 必 404。
        # 落终态并短路，任何调用方都不再发起必然失败的上游请求。
        set_host_status(repo_key, ADMIN_REQUIRED_STATUS, ADMIN_REQUIRED_STEP,
                        "repository admin authorization required")
        _record_outcome(provider, ADMIN_REQUIRED_STATUS)
        _audit_webhook_event("webhook.rebuild", {
            "repo_key": repo_key, "provider": provider,
            "action": ADMIN_REQUIRED_STATUS, "old_hook_id": int(old_id or 0),
            # 验签密钥重置属高价值写操作：留触发人，便于事后追责（C3 补充项）。
            "operator": operator,
        })
        raise WebhookAlignError(WEBHOOK_ADMIN_REQUIRED,
                                "repository admin authorization required")
    if not _candidates:
        raise WebhookAlignError(WEBHOOK_NO_CREDENTIAL,
                                "no credential available (owner admin required)")
    try:
        built = build_repo_webhook_with_candidates(
            cfg, repo_key, owner, repo, url, int(old_id or 0), _candidates)
    except Exception as e:  # noqa: BLE001 - 删旧/建新失败：按上游事实收敛凭据
        # Issue #7632：不再据 `removed` 清凭据（404=我们记的 id 不在，≠上游无
        # hook）；交由一次对账决定复用或清理，无法判定则不动。
        _reconcile_after_failed_build(repo_key, owner, repo,
                                      _candidates, url, e)
        _record_outcome(provider, "failed")
        _audit_webhook_event("webhook.rebuild", {
            "repo_key": repo_key, "provider": provider, "action": "failed",
            "old_hook_id": int(old_id or 0), "error": str(e)[:_ERR_TEXT_MAX],
            "operator": operator,
        })
        raise
    new_id, secret = built["hook_id"], built["secret"]
    add_managed_repo(repo_key, owner, repo, webhook_id=new_id,
                     webhook_secret=secret, webhook_url=url,
                     dev_scene=None, bot_username=None)
    clear_managed_repo_webhook_token(repo_key, provider)
    set_host_status(repo_key, "")
    _record_outcome(provider, "rebuilt")
    _audit_webhook_event("webhook.rebuild", {
        "repo_key": repo_key, "provider": provider, "action": "rebuilt",
        "old_hook_id": int(old_id or 0), "new_hook_id": new_id,
        "operator": operator,
    })
    return {"repo_key": repo_key, "webhook_id": new_id}


# ===== 生产入口：15min 对齐 + 对账调度 =====

#: 调度周期（秒）：对齐与对账同一轮串行执行，避免两批重建同仓
ALIGN_INTERVAL_SEC = 900

#: 启动后首次执行延迟（秒）：避开服务启动高峰
_INITIAL_DELAY_SEC = 15

#: 对齐任务分布式锁 TTL（秒）。**不能等于 `interval`**：单轮 = 存量对齐 + path A 清理 +
#: 对账，逐仓上游调用且候选令牌最多 5 个，实测耗时未测（评审待决策清单），按「>= 一个
#: 周期」取保守上界 4 倍周期；`ttl=interval` 会让长轮次的租约中途过期，另一实例并发进入
#: 并对同仓重建（双 hook / 密钥轮换竞争——正是本模块要消除的形态）。
#: <undecided> 4 倍周期是保守上界，需生产规模单轮 apply 耗时 P95 实测后定值。
ALIGN_LOCK_TTL_SEC = 4 * ALIGN_INTERVAL_SEC

#: 后台任务集合（与仓库既有 start_*_scheduler 同构）
_BG_TASKS: set = set()


def _align_batch_limit() -> int | None:
    """读写调度侧每轮对齐仓数上限（env ``WEBHOOK_ALIGN_BATCH``）。

    空（未设）→ None（不限，维持原全量行为）；正数 → 每轮只推进该数目的仓。
    非法（非数字/0/负数）→ **显式抛错**（fail-closed，绝不静默退化成全量扫描——
    那是本迁移要规避的撞锁/429 风险）；错误会冒泡到对齐阶段并被记日志，本轮不迁移。
    """
    raw = os.environ.get("WEBHOOK_ALIGN_BATCH", "").strip()
    if not raw:
        return None
    try:
        n = int(raw)
    except ValueError:
        raise ValueError(
            f"WEBHOOK_ALIGN_BATCH 非法值 {raw!r}：必须是正整数（接受 None=不限）"
        ) from None
    if n <= 0:
        raise ValueError(f"WEBHOOK_ALIGN_BATCH 非正值 {n}：必须是正整数")
    return n


def run_webhook_alignment_once(*, apply: bool = True, limit: int | None = None) -> dict:
    """执行一轮「存量对齐 + 拒绝台账对账」，供调度器与运维一次性重放共用。

    单仓失败已由两个子任务内部隔离；此处只做阶段兜底，任一阶段异常不阻断另一阶段。
    `limit` 透传给对齐阶段（运维手动重放时可显式限量）；调度器入口用
    ``_align_batch_limit()``（env ``WEBHOOK_ALIGN_BATCH``）注入。
    """
    out = {"align": {}, "stale_cleared": {}, "reconcile": {}}
    if limit is None:
        limit = _align_batch_limit()
    # A13（架构守护 F1）：新增的 15min 后台周期此前在 Tempo 完全不可见——「这轮跑没跑、
    # 跑到哪个仓」只能靠日志拼。整轮一个 span，逐仓 span 见 align/reconcile。
    from src.kernel.otel import feature_span as _feature_span

    with _feature_span("webhook.alignment.cycle", {"apply": bool(apply)}):
        return _run_webhook_alignment_stages(out, apply=apply, limit=limit)


def _run_webhook_alignment_stages(out: dict, *, apply: bool = True,
                                  limit: int | None = None) -> dict:
    """`run_webhook_alignment_once` 的阶段体（span 之外的部分，便于单测直接驱动）。"""
    try:
        out["align"] = align_webhook_secrets(apply=apply, limit=limit)
    except Exception as e:  # noqa: BLE001 - 对齐失败不阻断对账
        log.warning(f"webhook alignment cycle: align stage failed: {e}")
        out["align"] = {"error": str(e)[:_ERR_TEXT_MAX]}
    try:
        # path A 仓的 secret 残留：切读后会盖掉方言 token，且无其它自愈路径
        out["stale_cleared"] = clear_path_a_stale_secrets(apply=apply)
    except Exception as e:  # noqa: BLE001 - 清残留失败不阻断对账
        log.warning(f"webhook alignment cycle: stale-secret stage failed: {e}")
        out["stale_cleared"] = {"error": str(e)[:_ERR_TEXT_MAX]}
    if not apply:
        return out
    try:
        out["reconcile"] = reconcile_signature_rejects()
    except Exception as e:  # noqa: BLE001 - 对账失败不影响下一轮
        log.warning(f"webhook alignment cycle: reconcile stage failed: {e}")
        out["reconcile"] = {"error": str(e)[:_ERR_TEXT_MAX]}
    return out


async def _webhook_alignment_worker(interval: float = ALIGN_INTERVAL_SEC):
    from src.domains.runtime.public import distributed_lock
    from src.domains.mgmt.user.periodic_worker import run_blocking_cycle, run_periodic_loop

    async def _cycle():
        async with distributed_lock("webhook_alignment",
                                    ttl=int(max(ALIGN_LOCK_TTL_SEC, 4 * interval))) as acquired:
            if acquired:
                summary = await run_blocking_cycle(run_webhook_alignment_once)
                log.info(f"webhook alignment cycle: align={summary.get('align')} "
                         f"reconcile={summary.get('reconcile')}")

    await run_periodic_loop("webhook alignment worker", interval, _INITIAL_DELAY_SEC, _cycle)


def start_webhook_alignment_scheduler(interval: float = ALIGN_INTERVAL_SEC):
    """启动存量 webhook 对齐/对账定时任务（15min）。

    仅由 ``server_tasks.start_mgmt_tasks`` 登记（单点），停止见
    ``stop_webhook_alignment_scheduler``（同一组 shutdown 段）；无运行中的事件循环时
    只告警不抛错（脚本/测试导入安全）。
    """
    from src.domains.mgmt.user.periodic_worker import start_periodic_task
    return start_periodic_task(
        "webhook-alignment",
        lambda: _webhook_alignment_worker(interval),
        _BG_TASKS,
        f"Webhook alignment scheduler (interval={interval}s)",
    )


async def stop_webhook_alignment_scheduler():
    """优雅关闭：cancel 所有定时任务，等待在飞同步批次收尾后退出。"""
    from src.domains.mgmt.user.periodic_worker import stop_periodic_tasks
    await stop_periodic_tasks(_BG_TASKS, "Webhook alignment scheduler")
