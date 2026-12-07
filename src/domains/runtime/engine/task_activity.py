"""task_activity：task_messages 活跃度判定统一口径（Issue #1495）。

病根：回收/回炉链路原先用「created_at > cutoff 形状的逐字节比较谓词」做活跃度判定——
created_at 是 TEXT 列，该谓词是**逐字节字符串比较**，cutoff 由
Python `datetime.now(timezone.utc).isoformat()` 生成（T 分隔、带微秒、+00:00）。
两类现网存量/异形格式因此被系统性误判为「不活跃」：
  1. 表默认值行（SQLite `datetime('now')` / MySQL `now()` → 'YYYY-MM-DD HH:MM:SS'
     空格分隔）：同日内第 11 字节 ' '(0x20) < 'T'(0x54) → 恒早于 cutoff →
     长命令静默期（terraform apply / 长编译）的活跃任务被误判死任务：
     误杀旧进程 + attempts+1 → 三次后强制 failed。
  2. 无微秒 ISO 行（'...T08:00:00+00:00'）与同秒 cutoff
     （'...T08:00:00.123456+00:00'）比较：第 19 字节 '+'(0x2B) < '.'(0x2E) →
     同秒窗口塌陷为不活跃（与 health_scorer.py 记录的 '...:42+00:00' vs
     '...:42.916425+00:00' 字典序误判同一个坑）。

修法（Spec 拍板）：SQL 仅按 task_id（idx_task_messages_task 索引列）过滤取
created_at，**禁止在 SQL 里对 created_at 施任何函数运算**（4.8M 行表、索引不可
退化）；取回后 Python 侧宽容解析为 epoch，与 `now - window` 做数值比较。解析口径
复用 `src.domains.runtime.engine.health.parse_dt`（与 service._epoch_of / scheduler 判死扫描同源）：
- ISO 带微秒/无微秒、带 +00:00/Z 后缀均可解析；
- 空格分隔 naive 串按双后端语义解析（mysql=CST(+08:00) 墙钟、sqlite=UTC），
  与存储层归一口径（Issue #512）一致；
- 解析失败的行不计入活跃（保守：宁可误回收也不留死任务，延续既有取舍）。

窗口常量单点定义（Claim 兜底 600s / recover_orphans 1200s，数值沿用现状不调整，
Spec 明确「一处定义」指每值单点）；本模块所有函数均为纯内存计算（一次索引查询 +
字符串解析），无新增网络/磁盘 IO，调用方必须持有 db_lock。
"""
import time

# claim 兜底回收活跃窗口（秒）：SRE 执行 terraform apply 等长命令可达 900s 无事件
# 产出；600s 窗口让长命令有足够时间完成（数值沿用 service.py 现状，Spec 不调整）。
CLAIM_ACTIVITY_WINDOW_SECONDS = 600

# recover_orphans 活跃窗口（秒）：兼容 hermes 长命令静默窗口 + 分次等待策略
# （数值沿用 runtime.py RECOVER_ACTIVITY_WINDOW 默认值，Spec 不调整）。
RECOVER_ORPHANS_ACTIVITY_WINDOW_SECONDS = 1200

# 每任务最多检查的最近消息行数：单任务窗口内消息极少，覆盖静默期前的尾部产出
# 足够；行数上限防极端历史任务（万行消息）在 claim 循环内拖慢回收判定。
_MAX_ROWS_PER_TASK = 50

# Issue #3741：连续相同 tool+input 指纹的判据至少需要 2 步才有意义；上限用于防御
# 异常配置（如 10^9）把扫描拖慢——只读取封顶行数，超过上限的阈值永远不可能命中。
_MIN_REPEAT_STEPS = 2
_MAX_REPEAT_STEPS = 200

# Issue #5970：JSON 规范化后的「语义空入参」形态。这些入参不构成可区分指纹——
# atomcode 上游 tool.started 的 arguments 缺省即 "{}"，若照常参与指纹，同前缀的正常
# 命令序列会被判成同一步（repeated_step 误杀）。与 #5249 双空降级同域、为其超集。
# 含 JSON 空串 `'""'`：上游把入参落成 JSON 空串时，`json.loads('""')` → `''` →
# `json.dumps('')` 归一后仍是 `'""'`（字符串非空但语义为空），一并闭合。
_SEMANTIC_EMPTY_INPUTS = frozenset(("", "{}", "[]", "null", '""'))


def epoch_of(value) -> float | None:
    """库中时间串 → epoch 秒；不可解析返回 None。

    复用 health.parse_dt 的双后端口径（mysql=naive 视为 CST(+08:00)、
    sqlite=naive 视为 UTC），与 service._epoch_of / scheduler 判死扫描同源，
    不引入第三种解析口径。
    """
    if not value:
        return None
    try:
        from src.domains.runtime.engine.health import parse_dt
        _v = parse_dt(value)
        return float(_v) if _v is not None else None
    except Exception:
        return None


def has_recent_activity(cursor, task_id, window_seconds: int,
                        now_epoch: float | None = None) -> bool:
    """该任务最近 window_seconds 秒内是否有活跃（可解析）的 task_messages 产出。

    Args:
        cursor: 调用方在 db_lock 内持有的 DB 游标（不另开连接、不提交）。
        task_id: 任务 id（索引列过滤，SQL 形态对双后端一致）。
        window_seconds: 活跃窗口秒数（调用方取本模块具名常量）。
        now_epoch: 可注入当前 epoch（测试确定性用）；缺省取真实 UTC now。

    Returns:
        True = 窗口内有可解析的活跃产出（跳过回收）；False = 无产出/解析失败/
        查询异常（保守按「不活跃」处理，维持宁可误回收也不留死任务的取舍）。
    """
    try:
        cursor.execute(
            "SELECT created_at FROM task_messages WHERE task_id=? "
            "ORDER BY id DESC LIMIT ?",
            (task_id, _MAX_ROWS_PER_TASK))
        rows = cursor.fetchall()
    except Exception:
        return False  # 查询失败保守跳过检查（保持旧行为：回收）
    _cutoff = (now_epoch if now_epoch is not None else time.time()) - float(window_seconds)
    for (created_at,) in rows or []:
        _e = epoch_of(created_at)
        if _e is not None and _e >= _cutoff:
            return True
    return False


def last_activity_epoch(cursor, task_id):
    """该任务最近一条可解析的 task_messages.created_at → epoch 秒；无记录/解析失败 → None。

    与 `has_recent_activity` 同口径（索引列过滤 + Python 侧宽容解析），供
    `liveness.stall_verdict` 的无进展判据取「最后一次进展时间」。
    """
    try:
        cursor.execute(
            "SELECT created_at FROM task_messages WHERE task_id=? "
            "ORDER BY id DESC LIMIT ?",
            (task_id, _MAX_ROWS_PER_TASK))
        rows = cursor.fetchall()
    except Exception:
        return None
    latest = None
    for (created_at,) in rows or []:
        _e = epoch_of(created_at)
        if _e is not None and (latest is None or _e > latest):
            latest = _e
    return latest


def last_progress_epoch(cursor, task_id):
    """该任务最近一条**真实进展**（排除 heartbeat 事件）的 created_at → epoch。

    Issue #5165 复审：``last_activity_epoch`` 统计全部 task_messages，而心跳本身也落
    task_messages（executor 周期写 type='heartbeat'），导致「进展」判据把心跳也算进去、
    与 ``last_heartbeat_epoch`` 退化为同一信号。这里显式排除心跳，只保留 stdout/工具等
    真实进展，使服务端「真实进展」与「进程心跳」两条判据真正独立。
    """
    try:
        cursor.execute(
            "SELECT created_at FROM task_messages WHERE task_id=? "
            "AND (type IS NULL OR type<>'heartbeat') "
            "ORDER BY id DESC LIMIT ?",
            (task_id, _MAX_ROWS_PER_TASK))
        rows = cursor.fetchall()
    except Exception:
        return None
    latest = None
    for (created_at,) in rows or []:
        _e = epoch_of(created_at)
        if _e is not None and (latest is None or _e > latest):
            latest = _e
    return latest


def last_heartbeat_epoch(cursor, task_id):
    """该任务最近一条结构化心跳（type='heartbeat'）的 created_at → epoch；无则 None。

    Issue #5165：worker 在无 stdout 期间按心跳周期上报 ``heartbeat`` 事件，落
    task_messages。服务端据此区分「进程存活 + 心跳」与「彻底无进展」：
    最近心跳在 stale 窗口内即视为活跃，不因无日志回炉；无心跳字段（旧 worker）
    返回 None，调用方回退 stdout 口径，避免升级期误杀。
    """
    try:
        cursor.execute(
            "SELECT created_at FROM task_messages WHERE task_id=? AND type='heartbeat' "
            "ORDER BY id DESC LIMIT 1",
            (task_id,))
        row = cursor.fetchone()
    except Exception:
        return None
    if not row:
        return None
    return epoch_of(row[0])


def has_no_recent_activity(cursor, task_id, window_seconds: int,
                           now_epoch: float | None = None) -> bool:
    """Issue #2793：running 任务在 window_seconds 内是否**无**活跃产出（假死判据）。

    与 `has_recent_activity` 共用同一活跃度口径（`task_messages.created_at` 宽容
    解析 → epoch 数值比较，SQL 内不对时间列做函数运算），语义取反即可；
    单独具名以固定「无进展」测试 seam，避免调用方各写一套取反逻辑。
    """
    return not has_recent_activity(cursor, task_id, window_seconds, now_epoch=now_epoch)


# ── Issue #5222：有效进展（工具心跳 / 消息产出）时间戳读取 ───────────────────

#: 每类时间戳最多回看的行数：单类 LIMIT 1 会被一条时间不可解析的行打成 None，
#: 多取几行让解析失败的脏行不至于抹掉真实进展（同类消息在窗口内本就很少）。
#: B2 数值登记（docs/issue-5222/plan.md §2.2.1）：20 = 窗内单类消息量上界（工具类
#: 实际个位数）+ 脏行容错余量；再大会无谓拉长 sweeper 的 db_lock 临界区扫描。
_PROGRESS_PROBE_ROWS = 20


def _latest_epoch_of(cursor, task_id, types=None) -> float | None:
    """该任务 `types` 类消息里最新一条可解析的 created_at（epoch 秒）。

    `types=None` 表示不限类型（= 全部执行流事件）。SQL 只按 task_id（索引列）+ type 过滤，
    不对 created_at 施函数运算（同 #1495 约定）；类型分类集合由 `liveness` 单点提供。
    """
    try:
        if types:
            _types = tuple(types)
            _ph = ",".join("?" * len(_types))
            cursor.execute(
                f"SELECT created_at FROM task_messages WHERE task_id=? AND type IN ({_ph}) "
                "ORDER BY id DESC LIMIT ?", (task_id, *_types, _PROGRESS_PROBE_ROWS))
        else:
            cursor.execute(
                "SELECT created_at FROM task_messages WHERE task_id=? "
                "ORDER BY id DESC LIMIT ?", (task_id, _PROGRESS_PROBE_ROWS))
        rows = cursor.fetchall()
    except Exception:
        return None
    for (created_at,) in rows or []:
        _e = epoch_of(created_at)
        if _e is not None:
            return _e
    return None


def progress_timestamps(cursor, task_id, tool_types=None, progress_types=None,
                        reasoning_types=None) -> dict:
    """Issue #5222：四类时间戳（epoch 秒，None = 从未观测到）。

    返回键与 `liveness.classify_progress()` 的入参同名，调用方直接展开传入：

        {"last_activity_at", "last_tool_call_at", "last_reasoning_at",
         "last_effective_progress_at"}

    - `last_activity_at`：任何执行流事件（含 reasoning/step_start）→ 「reasoning 空转」诊断信号；
    - `last_tool_call_at`：tool_use / tool_result / tool_finish → 工具心跳；
    - `last_reasoning_at`：reasoning → 推理是否还在输出；
    - `last_effective_progress_at`：工具调用 + 消息产出（**不含** reasoning / step_*）。

    类型集合缺省取 `liveness` 的常量（单一来源，禁止调用方各写一份）。调用方必须持有
    db_lock；四次索引查询、纯读，无网络/磁盘额外交互。异常返回全 None（调用方按
    「无进展数据」保守处理，与 #1495 的取舍一致）。
    """
    from src.domains.runtime.engine import liveness
    return {
        "last_activity_at": _latest_epoch_of(cursor, task_id),
        "last_tool_call_at": _latest_epoch_of(
            cursor, task_id, tool_types or liveness.TOOL_CALL_EVENT_TYPES),
        "last_reasoning_at": _latest_epoch_of(
            cursor, task_id, reasoning_types or liveness.REASONING_EVENT_TYPES),
        "last_effective_progress_at": _latest_epoch_of(
            cursor, task_id, progress_types or liveness.EFFECTIVE_PROGRESS_EVENT_TYPES),
    }


def _tool_input_fingerprint(tool, input_json) -> str:
    """tool+input → 稳定指纹。

    input_json 是服务端已脱敏的 JSON 串；同一工具同一入参可能因键序/空白差异得到不同
    字符串，故先尝试解析为对象并按 key 排序重新序列化（失败则原样 strip 兜底）。
    tool 名大小写不敏感（acp 后端存在 `Bash`/`bash` 混写）。
    返回 sha1 前 16 位十六进制；空指纹表示「该步无可比对内容」，调用方跳过。

    **语义空入参**（空串 `""` / `{}` / `[]` / `null` / JSON 空串 `'""'` 归一后，含 tool 非空）
    一律返回空串（Issue #5970 / #6049）：atomcode 上游 `tool.started` 的 `arguments` 缺省即 `"{}"`，
    若照常参与指纹，指纹退化为 `sha1(tool)` 与命令内容无关——tool 名还被上游截断成 90 字符
    标签时，同前缀的正常命令序列会被 `repeated_tool_steps` 误判为空转（实证 31 步）。
    #5249 的双空分支（tool 与 input 同时为空）是本判定的子集，语义不变。
    """
    import hashlib
    import json as _json
    _tool = str(tool or "").strip().lower()
    _raw = input_json if isinstance(input_json, str) else ""
    _norm = _raw.strip()
    if _norm:
        try:
            _obj = _json.loads(_norm)
            # 空对象/空数组/None 等价于「无入参」——不计为重复证据（Issue #6049）。
            if _obj is None or _obj == {} or _obj == []:
                return ""
            _norm = _json.dumps(_obj, sort_keys=True, separators=(",", ":"),
                                ensure_ascii=False)
        except Exception:
            pass
    if _norm in _SEMANTIC_EMPTY_INPUTS:
        # tool 有值也返回空串：入参语义为空时工具名不构成可区分的判据。
        # 双空（tool 与 input 同时为空）是这里的子集：_norm == "" 已在集合内（Issue #5249 / #6049）。
        return ""
    return hashlib.sha1(f"{_tool}\n{_norm}".encode("utf-8", "replace")).hexdigest()[:16]


def repeated_tool_steps(cursor, task_id, window_seconds: int, min_repeats: int,
                        now_epoch: float | None = None) -> dict | None:
    """Issue #3741：检测「连续 N 步 tool+input 指纹相同」的无进展空转。

    与 #2793 的活跃度判据互补：空转任务每 ~115s 仍写一条 tool_use，活跃度恒为 true，
    只有指纹重复能识别。取最近至多 `max(min_repeats, _MAX_ROWS_PER_TASK)` 条 tool_use
    （索引列 task_id 过滤，SQL 内不对时间列做函数运算），从最新一条往回统计连续相同
    指纹；**最新一条必须在窗口内**，窗口外的行不参与——避免旧任务的历史重复被当成本轮空转。

    判据只依赖「指纹重复」，不含「静默时长」，因此不会重演 #1495 长命令静默误杀。

    Args:
        cursor: 调用方在 db_lock 内持有的 DB 游标（不另开连接、不提交）。
        task_id: 任务 id。
        window_seconds: 参与统计的窗口（秒）。调用方取 `_no_progress_repeat_window` 推导值：
            与 `no_progress_timeout_sec` **解耦**——115s/步的节奏下 600s 阈值窗口只装得下
            约 5 步，8 步阈值会永远 miss（PR #2160 审查 ①）。
        min_repeats: 连续相同指纹的最小步数；< 2 视为关闭（返回 None）。
        now_epoch: 可注入当前 epoch（测试确定性用）。

    Returns:
        命中返回 `{tool, fingerprint, repeats, first_seq, last_seq, skipped,
        window_seconds}`；未命中/数据不足/查询异常返回 None。
    """
    try:
        _min = int(min_repeats)
    except (TypeError, ValueError):
        return None
    if _min < _MIN_REPEAT_STEPS:
        return None
    if _min > _MAX_REPEAT_STEPS:
        return None
    _limit = min(max(_min, _MAX_ROWS_PER_TASK), _MAX_REPEAT_STEPS)
    try:
        cursor.execute(
            "SELECT seq, tool, input_json, created_at FROM task_messages "
            "WHERE task_id=? AND type='tool_use' ORDER BY id DESC LIMIT ?",
            (task_id, _limit))
        rows = cursor.fetchall()
    except Exception:
        return None
    if not rows:
        return None
    _cutoff = (now_epoch if now_epoch is not None else time.time()) - float(window_seconds)
    _latest_epoch = epoch_of(rows[0][3])
    if _latest_epoch is None or _latest_epoch < _cutoff:
        return None

    _base_fp = ""
    _base_tool = ""
    _repeats = 0
    _skipped = 0
    _first_seq = None
    _last_seq = None
    for _seq, _tool, _input_json, _created in rows:
        _epoch = epoch_of(_created)
        if _epoch is not None and _epoch < _cutoff:
            break
        _fp = _tool_input_fingerprint(_tool, _input_json)
        if not _fp:
            # Issue #5970：语义空入参（atomcode 恒 "{}"）不可比对 → 跳过该步、不计入连续
            # 计数。不在此 break：break 会让「空入参与非空入参混排」提前截断计数，掩盖
            # 真实空转；跳过只丢该步证据，同 tool+同非空入参的连续语义保持不变。
            _skipped += 1
            continue
        if not _base_fp:
            _base_fp = _fp
            _base_tool = str(_tool or "").strip()
            _repeats = 1
            _first_seq = _last_seq = _seq
            continue
        if _fp != _base_fp:
            break
        _repeats += 1
        _first_seq = _seq
    if _repeats < _min:
        return None
    return {
        "tool": _base_tool,
        "fingerprint": _base_fp,
        "repeats": _repeats,
        "skipped": _skipped,
        "first_seq": _first_seq,
        "last_seq": _last_seq,
        "window_seconds": float(window_seconds),
    }
