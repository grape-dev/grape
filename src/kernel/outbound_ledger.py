"""Issue #453 最小根治版：代发内容台账（outbound_content_ledger）。

纲领："问谁发起的，别问用谁的钥匙。"
- 写侧：所有经我们发出的内容（评论/建 Issue/编辑正文），发送成功后把 VCS 返回的
  ID 记进本地表；先记进程内 TTL 集合再落盘，消灭"INSERT 未落盘 webhook 先到"的毫秒竞态。
- 读侧：webhook 事件回来时按同一 ID（评论族）或内容指纹（编辑回声）查表——
  命中 = 我们发的 → 拦（reason=outbound_ledger_hit）；无记录 = 用户的 → 放行。
- 查询异常一律放行（宁漏拦不误杀，兜底判断 bot 名单作为第二道网接手）。
- 保留 30 天（webhook 不会晚到一个月，防膨胀）。

场景对应：docs/issue-453/spec.md S11-S16。
"""
import hashlib
import threading
import time

from src.kernel.config import log
from src.kernel.ports import pipeline as _pipeline

# 进程内 TTL 集合：发送响应返回后、INSERT 落盘前 webhook 先到的竞态窗口（S12-3）
_TTL_SECONDS = 300
_TTL_SET: dict = {}  # key -> expire_ts
_TTL_LOCK = threading.Lock()

_RETENTION_DAYS = 30
_last_cleanup_day = ""
# S30-G5：issue_close / issue_meta 对账时效窗口（秒）——共享键动作的回声必然紧邻
# 发送动作到达；窗口外旧记录不参与对账，用户手动操作不误拦
_META_WINDOW_SECONDS = 1800
# 建表一次性标记（审查 D6 性能优化）：记录已建表的 db 连接对象——同一连接跳过 DDL，
# 连接更换（reload/后端切换）自动失效重跑
_TABLE_READY_CONN = None


# 系统回帖标记（与 token_resolver/event_pipeline 各写入点一致）——指纹计算前剥离：
# GitCode 内容净化会剥掉 HTML 注释，webhook 回流的正文无 marker，两侧指纹必须同构
_MARKER = "<!-- grape-auto-comment -->"


def strip_marker(text: str) -> str:
    """剥离 grape-auto-comment 标记（含残留的换行），返回对账用正文。"""
    if not text:
        return ""
    return text.replace(_MARKER, "").strip()


def content_hash_md5(text: str) -> str:
    """内容指纹（S11-5 辅键：provider 不返回 ID / issue 编辑回声 S14 用）。

    一律对剥离 marker 后的正文计算：GitCode 回流正文无 marker，发送侧带 marker，
    不剥离则两侧指纹永远对不上。
    """
    _t = strip_marker(text)
    if not _t:
        return ""
    return hashlib.md5(_t.encode("utf-8", "ignore")).hexdigest()


def _ttl_key(provider: str, repo_key: str, content_type: str, content_id: str) -> str:
    return f"{provider}|{repo_key}|{content_type}|{content_id}"


# Issue #4965（Spec-P2）：跨进程清除墓碑。forget_outbound 只弹本进程 _TTL_SET，
# 而部署默认多 worker（scripts/start-worker.py _DEFAULT_WORKERS=2）——其它进程
# 在 300s 内仍会命中自己的 TTL。故在持久 meta 里写清除时间戳，TTL 命中时核对：
# 墓碑时间 >= 该 TTL 条目写入时间（expire-300）→ 视为已清除，忽略 TTL。
_FORGOTTEN_KEY_PREFIX = "outbound_forgotten:"


def _forgotten_meta_key(provider: str, repo_key: str, content_type: str,
                        content_id: str) -> str:
    return _FORGOTTEN_KEY_PREFIX + _ttl_key(provider, repo_key, content_type, content_id)


def _outbound_forgotten_after(provider: str, repo_key: str, content_type: str,
                              content_id: str, since_ts: float) -> bool:
    """该坐标在 since_ts 之后是否被受控清除（跨进程）。读失败一律按未清除（保留 TTL 命中）。"""
    try:
        _raw = _pipeline.get_meta_value_any(
            _forgotten_meta_key(provider, repo_key, content_type, content_id))
        if not _raw:
            return False
        return float(_raw) >= float(since_ts)
    except Exception as e:  # noqa: BLE001 - 墓读失败不得改变既有 TTL 语义
        log.warning(f"outbound_ledger forgotten tombstone read failed: {e}")
        return False


def _ensure_table():
    """幂等建表的调用方缓存（表结构与索引引导归 mgmt 域）。

    本函数只做「同一连接上只引导一次」的缓存：进程内首次调用后记录已就绪的 db 连接对象，
    同一连接不再重跑 DDL——消除热路径上每条 webhook 事件 3-5 条带 db_lock 的
    CREATE/information_schema 往返（高并发时的全局锁串行化点）。
    绑定连接对象而非布尔标记：测试隔离层会 reload(session_manager) 换新连接，
    新库（新连接）上须重新建表，标记随连接失效自动重跑，语义不变。
    DDL 本体在 `domains.mgmt.public.ensure_outbound_ledger_table`（表归 mgmt；
    连接按拓扑自适应，三库下不再往进程库建表）。
    """
    global _TABLE_READY_CONN
    from src.kernel.session_manager import db
    if _TABLE_READY_CONN is db:
        return
    _pipeline.ensure_outbound_ledger_table()
    _TABLE_READY_CONN = db


def _cleanup_expired():
    """保留 30 天（S11-6）；每天最多清一次，失败不影响主流程。

    截止时间在 Python 侧计算（可移植方言：不带 datetime('now','-N days') 修饰符），
    删除语句本体在 mgmt 域（表归 mgmt）。
    """
    global _last_cleanup_day
    _today = time.strftime("%Y-%m-%d")
    if _today == _last_cleanup_day:
        return
    _last_cleanup_day = _today
    try:
        from datetime import datetime, timedelta
        _cutoff = (datetime.now() - timedelta(days=_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        _pipeline.purge_outbound_ledger_before(_cutoff)
    except Exception as e:
        log.warning(f"outbound_ledger cleanup failed: {e}")


def record_outbound(provider: str, repo_key: str, content_type: str, content_id: str,
                    issue_number: str = "", actor_identity: str = "",
                    origin_channel: str = "webhook", origin_task: str = "",
                    content_hash: str = "") -> bool:
    """写侧记账（S12）：发送成功后调用。best-effort——入账失败不阻断发送、不抛异常。

    content_type: issue_comment / issue / issue_edit
    content_id:   VCS 返回的内容 ID（评论 ID / issue 编号）；编辑回声无 ID 时传 issue_number 兼值
    """
    if not provider or not repo_key or not content_type:
        return False
    _cid = str(content_id or issue_number or "")
    if not _cid:
        return False
    # 先记 TTL 集合（毫秒竞态窗口内可查，S12-3）
    with _TTL_LOCK:
        _TTL_SET[_ttl_key(provider, repo_key, content_type, _cid)] = time.time() + _TTL_SECONDS
    try:
        _ensure_table()
        _pipeline.record_outbound_ledger(
            provider, repo_key, content_type, _cid,
            issue_number=str(issue_number or ""),
            actor_identity=actor_identity or "",
            origin_channel=origin_channel or "webhook",
            origin_task=origin_task or "",
            content_hash=content_hash or "",
            created_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        _cleanup_expired()
        return True
    except Exception as e:
        log.warning(f"outbound_ledger record failed (non-blocking, TTL set still guards): {e}")
        return False


def forget_outbound(provider: str, repo_key: str, content_type: str,
                    content_id: str) -> int:
    """Issue #4965：清除一条代发记录的内存 TTL 标记 + 持久台账行 + 跨进程清除墓碑。

    仅供「事件所属仓库 owner/维护者受控清除自循环标记」调用；返回删除的台账行数。
    步骤：① 弹本进程 TTL；② 写持久清除墓碑（让其它 worker 进程的 TTL 也失效）；
    ③ 删持久台账行。墓碑写失败记日志但不阻断（本进程 TTL 已清、持久行仍会删）。
    """
    _cid = str(content_id or "")
    if not provider or not repo_key or not content_type or not _cid:
        return 0
    with _TTL_LOCK:
        _TTL_SET.pop(_ttl_key(provider, repo_key, content_type, _cid), None)
    try:
        _pipeline.set_meta_value_any(
            _forgotten_meta_key(provider, repo_key, content_type, _cid),
            str(time.time()))
    except Exception as e:  # noqa: BLE001 - 墓碑写失败仅影响跨进程 300s 窗口
        log.warning(f"outbound_ledger forget tombstone write failed "
                    f"(provider={provider}, repo={repo_key}, type={content_type}, id={_cid}): {e}")
    try:
        _ensure_table()
        return int(_pipeline.delete_outbound_ledger_by_cid(
            provider, repo_key, content_type, _cid) or 0)
    except Exception as e:  # noqa: BLE001 - 台账清理失败记日志，不阻断重派
        log.warning(f"outbound_ledger forget failed (provider={provider}, "
                    f"repo={repo_key}, type={content_type}, id={_cid}): {e}")
        return 0


def is_our_outbound(provider: str, repo_key: str, content_type: str, content_id: str,
                    content_hash: str = "", require_hash_for_edit: bool = True) -> bool:
    """读侧对账（S13）：命中 = 我们发的。查询异常一律返回 False（放行，零误杀）。

    **只有精确 ID 命中才返回 True**。content_hash 仅用于辅助核对：有 ID 但表内该 ID
    记录的指纹与事件侧不一致时**只告警不拦**（指纹可能因平台净化/格式化产生差异，
    不能让指纹误差拦截正常事件）。

    issue_edit 特例（S14）：content_id 是 issue 编号而非全局唯一 ID——用户编辑同一 issue
    的正常事件会与我们的编辑记账同键。因此 issue_edit **必须指纹同时一致**才算命中
    （ID 同键 + 指纹不同 → 只告警放行），否则用户编辑被误拦。

    issue_close / issue_meta 特例（S30，G5）：与 issue_edit 同病——编号是共享键，
    "我们关过一次 → 30 天内谁关都算我们的"会误拦用户手动操作。解法与 S11-4 的
    竞态假设同构：webhook 回流必然紧邻发送动作（毫秒到秒级）。这两类对账要求
    **编号命中 + 台账记录在时效窗口内**（默认 30 分钟）才算命中；窗口外的旧记录
    不参与对账（宁可漏拦一条迟到回声，不误拦用户 30 天内的手动操作——零误杀
    优先级高于零漏拦）。
    """
    _cid = str(content_id or "")
    if not provider or not repo_key or not _cid:
        return False
    _is_edit = content_type == "issue_edit"
    # issue / issue_opened 与 issue_close/issue_meta 同病：对账键是**issue 编号**，而编号是共享键 ——
    # 我们在该 issue 下发过评论就会记一条同键台账，于是用户后来真正新建/重开该 issue 的
    # issue_opened 被当成"自己创建的回流"直接跳过（2026-11-16 Issue #93 实证：用户提的 issue
    # 被判 outbound_ledger_hit，事件失败且无法重派）。回流必然紧邻发送动作（毫秒到秒级），
    # 所以这里也要求台账记录落在时效窗口内才命中，宁可漏拦迟到回声，不误拦用户新事件。
    _is_meta_like = content_type in ("issue_close", "issue_meta", "issue", "issue_opened")
    now = time.time()
    # 1) TTL 集合（INSERT 未落盘的竞态窗口）——issue_edit 不走 TTL（编号非唯一键，
    #    TTL 命中无法区分"我们的编辑回声"与"用户编辑同号 issue"）
    if not _is_edit:
        _ttl_exp = 0.0
        with _TTL_LOCK:
            for k in [k for k, exp in _TTL_SET.items() if exp < now]:
                _TTL_SET.pop(k, None)
            _ttl_exp = float(_TTL_SET.get(
                _ttl_key(provider, repo_key, content_type, _cid), 0) or 0)
        if _ttl_exp > now:
            # Issue #4965：TTL 命中时核对跨进程清除墓碑——其它 worker 进程在
            # forget_outbound 后仍持有本进程 TTL，墓碑晚于 TTL 写入则视为已清除。
            if not _outbound_forgotten_after(
                    provider, repo_key, content_type, _cid,
                    _ttl_exp - _TTL_SECONDS):
                return True
    # 2) 持久表（SQL 在 mgmt 域：outbound_content_ledger 归 mgmt）
    try:
        _ensure_table()
        if _is_edit:
            # 编辑回声：ID（issue 编号）+ 指纹双命中才拦
            if not content_hash:
                return False
            return _pipeline.outbound_ledger_has_edit(
                provider, repo_key, content_type, _cid, content_hash)
        if _is_meta_like:
            # close/meta 回声（S30-G5）：编号命中 + 时效窗口双确认——
            # created_at 解析失败/为空按"不在窗口"处理（放行，零误杀）
            _cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - _META_WINDOW_SECONDS))
            return _pipeline.outbound_ledger_has_within(
                provider, repo_key, content_type, _cid, _cutoff)
        if _pipeline.outbound_ledger_has_id(provider, repo_key, content_type, _cid):
            return True
        # ID 未命中时指纹仅作旁路核对信号（不参与拦截判定）
        if content_hash:
            _row = _pipeline.outbound_ledger_row_by_hash(provider, content_hash, repo_key)
            if _row:
                log.warning(f"outbound_ledger: content hash matches (provider={provider}, "
                            f"repo={repo_key}, ledger_id={_row[0]}) but event ID {_cid} not in ledger "
                            f"— possible provider ID drift or replay; ALLOW-THROUGH (no block)")
        return False
    except Exception as e:
        log.warning(f"outbound_ledger lookup failed (allow-through): {e}")
        return False


def origin_task_of(provider: str, repo_key: str, content_type: str, content_id: str) -> str:
    """该代发内容由哪个任务创建（台账 origin_task）；无记录返回空串。

    仅供 merge 端点判「同任务自审自合」用：查询异常一律返回空串（fail-open），
    由调用方记告警——台账是旁证，不承担唯一拦截职责。
    """
    if not provider or not repo_key or not content_type or not content_id:
        return ""
    try:
        _ensure_table()
        return _pipeline.outbound_ledger_origin_task(
            provider, repo_key, content_type, str(content_id))
    except Exception as e:
        log.warning(f"outbound_ledger origin_task lookup failed (fail-open): {e}")
        return ""


def session_touched_pr(provider: str, repo_key: str, origin_task: str,
                       pr_number: str) -> bool:
    """同会话是否已成功写过该 PR（建/改 PR 与 PR 评论都算，Issue #6911）。

    供 PR 元数据写守卫判定「同会话成功写事件」。查询只认 PR 号段，不把 Issue
    目标写的行当成 PR 证据。台账查询异常返回 False（未命中）。
    """
    if not provider or not repo_key or not origin_task or not pr_number:
        return False
    try:
        _ensure_table()
        return bool(_pipeline.outbound_ledger_session_touched_pr(
            provider, repo_key, str(origin_task), str(pr_number)))
    except Exception as e:  # noqa: BLE001 - 旁证查询失败按未命中
        log.warning(f"outbound_ledger session_touched_pr lookup failed "
                    f"(treat as miss): {e}")
        return False


def extract_content_id(resp, content_type: str = "issue_comment") -> str:
    """从 VCS 创建响应提取内容 ID——**分平台字段归一**（写侧）。

    - issue_comment：GitCode/GitCode 风格响应为 {"id": ...}；GitHub 同为 {"id": ...}
      （评论 ID，与 webhook object_attributes.id / comment.id 同源）
    - issue：issue 编号（number/iid 优先）——`id` 是 VCS 内部主键，与事件侧不同源，跳过
    """
    if not isinstance(resp, dict):
        return ""
    if content_type == "issue":
        for key in ("number", "iid", "id"):
            v = resp.get(key)
            if v is not None and str(v) != "":
                return str(v)
        return ""
    for key in ("id", "comment_id", "number", "iid"):
        v = resp.get(key)
        if v is not None and str(v) != "":
            return str(v)
    return ""


def extract_event_content_id(provider: str, payload: dict) -> str:
    """从 webhook payload 提取内容 ID（读侧，S13/S16）。

    D44/S66：按 payload **形态**派生（行为派生，消平台名分支）：
    - comment.id 存在 = GitHub 系评论事件（issue-comment / review_comment）
    - object_attributes.id 存在 = Gitee 系 Note Hook（issue/PR 评论同源）
    - 两者并存时评论键优先（与存量 github 分支次序一致；Gitee 系 Note Hook
      无顶层 comment 键，行为不变）；issue_opened 编号对账豁免之后用。
    - provider 参数保留仅为签名兼容，不参与分支。
    """
    if not isinstance(payload, dict):
        return ""
    # D2/D3（Issue #5302）：归一化已按平台卡 webhook_content_key_paths 产出内容键，
    # 守卫优先读 canonical 字段，不再各分支自猜 comment.id / object_attributes.id。
    _canonical = payload.get("_canonical_content_key")
    if _canonical:
        return str(_canonical)
    _oa = payload.get("object_attributes") if isinstance(payload.get("object_attributes"), dict) else {}
    _c = payload.get("comment") if isinstance(payload.get("comment"), dict) else {}
    return str(_c.get("id") or _oa.get("id") or "")
