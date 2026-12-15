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
    try:
        cursor.execute(
            "SELECT created_at FROM task_messages WHERE task_id=? "
            "ORDER BY id DESC LIMIT ?",
            (task_id, _MAX_ROWS_PER_TASK))
        rows = cursor.fetchall()
    except Exception:
        return False
    _cutoff = (now_epoch if now_epoch is not None else time.time()) - float(window_seconds)
    for (created_at,) in rows or []:
        _e = epoch_of(created_at)
        if _e is not None and _e >= _cutoff:
            return True
    return False


def last_activity_epoch(cursor, task_id):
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
    return not has_recent_activity(cursor, task_id, window_seconds, now_epoch=now_epoch)


# ── Issue #5222：有效进展（工具心跳 / 消息产出）时间戳读取 ───────────────────
#: 多取几行让解析失败的脏行不至于抹掉真实进展（同类消息在窗口内本就很少）。
#: B2 数值登记（docs/issue-5222/plan.md §2.2.1）：20 = 窗内单类消息量上界（工具类
#: 实际个位数）+ 脏行容错余量；再大会无谓拉长 sweeper 的 db_lock 临界区扫描。

_PROGRESS_PROBE_ROWS = 20


def _latest_epoch_of(cursor, task_id, types=None) -> float | None:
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
    from src.domains.runtime.engine import liveness
    return {
        "last_activity_at": _latest_epoch_of(cursor, task_id),
        "last_tool_call_at": _latest_epoch_of(
            cursor, task_id, tool_types or liveness.TOOL_CALL_EVENT_TYPES),
        "last_reasoning_at": _latest_epoch_of(
            cursor, task_id, reasoning_types or liveness.REASONING_EVENT_TYPES),
        "last_effective_progress_at": _latest_epoch_of(
            cursor, task_id, progress_types or liveness.EFFECTIVE_PROGRESS_EVENT_TYPES),
        "tool_open_since": open_tool_epoch(cursor, task_id),
    }



def _latest_tool_row(cursor, task_id, types):
    """最近一条**工具**行（``(type, created_at)``，时间不可解析的行跳过往前看）。

    工具类判据只需要一次扫描就能回答两个问题：
    「最后一次工具调用是什么时候」（``type`` 无关）与「现在是不是有工具在飞」
    （最新一行是 ``tool_use`` 即为在飞）。查询按 `id DESC` 首见即最新；脏时间行跳过
    继续往前，与 `_latest_epoch_of` 同口径。返回 ``None`` 表示没有可用的工具行。
    """
    _types = tuple(types)
    _ph = ",".join("?" * len(_types))
    try:
        cursor.execute(
            f"SELECT type, created_at FROM task_messages WHERE task_id=? "
            f"AND type IN ({_ph}) ORDER BY id DESC LIMIT ?",
            (task_id, *_types, _PROGRESS_PROBE_ROWS))
        rows = cursor.fetchall()
    except Exception:
        return None
    for _row in rows or []:
        # 只接受 (type, created_at) 两列：形如单列的游标（测试替身/旧调用点）无法判定
        # 事件类型，按「没有工具行」保守返回，不臆测。
        if not _row or len(_row) < 2:
            return None
        mtype, created_at = _row[0], _row[1]
        _e = epoch_of(created_at)
        if _e is None:
            continue
        return str(mtype or "").strip().lower(), _e
    return None


def open_tool_epoch(cursor, task_id) -> float | None:
    """在飞工具的起点：最后一条工具行是 `tool_use` 时它的时刻，否则 None。

    「工具在飞」= 该工具已有 `tool_use`、尚无 `tool_result`/`tool_finish`。这回答的是
    「引擎是不是正在等一条命令」，与「有进展」（工具已经产出）是两个事实，判据据此把
    长命令/长终端输出和模型流中断区分开（`liveness.classify_progress` 的 tool_running）。

    与 `progress_timestamps` 共用 `_latest_tool_row` 的同一次扫描口径；单独具名是给
    只看在飞事实的调用方与用例用。
    """
    from src.domains.runtime.engine import liveness as _lv
    _row = _latest_tool_row(
        cursor, task_id, _lv.TOOL_USE_EVENT_TYPES | _lv.TOOL_RESULT_EVENT_TYPES)
    if _row is None:
        return None
    _mtype, _epoch = _row
    return _epoch if _mtype in _lv.TOOL_USE_EVENT_TYPES else None


def progress_timestamps(cursor, task_id, tool_types=None, progress_types=None,
                        reasoning_types=None) -> dict:
    """判据要的四类时间戳 + 在飞起点（**四条查询**，锁内少一次扫描）。

    `last_tool_call_at` 与 `tool_open_since` 由同一次工具行扫描得出（Issue #6614 复审：
    无进展 sweeper 在全局 `db_lock` 内逐任务执行，多一条 `task_messages` 查询就多一次
    20 行扫描、多占一次全局锁；合并后与原语义完全一致——仍是「最后一条工具行」）。
    调用方必须持有 `db_lock`；异常返回全 None（调用方按「无进展数据」保守处理）。
    """
    from src.domains.runtime.engine import liveness
    _tool_row = _latest_tool_row(cursor, task_id, tool_types or liveness.TOOL_CALL_EVENT_TYPES)
    _tool_epoch = None if _tool_row is None else _tool_row[1]
    _open_since = (None if _tool_row is None
                   or _tool_row[0] not in liveness.TOOL_USE_EVENT_TYPES
                   else _tool_row[1])
    return {
        "last_activity_at": _latest_epoch_of(cursor, task_id),
        "last_tool_call_at": _tool_epoch,
        "last_reasoning_at": _latest_epoch_of(
            cursor, task_id, reasoning_types or liveness.REASONING_EVENT_TYPES),
        "last_effective_progress_at": _latest_epoch_of(
            cursor, task_id, progress_types or liveness.EFFECTIVE_PROGRESS_EVENT_TYPES),
        "tool_open_since": _open_since,
    }


def _tool_input_fingerprint(tool, input_json) -> str:
    import hashlib
    import json as _json
    _tool = str(tool or "").strip().lower()
    _raw = input_json if isinstance(input_json, str) else ""
    _norm = _raw.strip()
    if _norm:
        try:
            _obj = _json.loads(_norm)
            if _obj is None or _obj == {} or _obj == []:
                return ""
            _norm = _json.dumps(_obj, sort_keys=True, separators=(",", ":"),
                                ensure_ascii=False)
        except Exception:
            pass
    if _norm in _SEMANTIC_EMPTY_INPUTS:
        return ""
    return hashlib.sha1(f"{_tool}\n{_norm}".encode("utf-8", "replace")).hexdigest()[:16]


def repeated_tool_steps(cursor, task_id, window_seconds: int, min_repeats: int,
                        now_epoch: float | None = None) -> dict | None:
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
