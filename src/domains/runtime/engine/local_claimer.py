
import asyncio
import json
import os
import random
import threading
import time
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.env_values import env_positive_float, env_positive_int

CLAIMER_ENABLED = os.environ.get("GRAPE_LOCAL_CLAIMER", "1").strip().lower() in ("1", "true", "yes", "on")

# 本机直连兜底延迟（local-claimer-backstop-design）：任务入队后先给远端 worker 一个
# 专属认领窗口（worker 3s 轮询 + 0~0.9s jitter，15s ≈ 4-5 轮机会），窗口内本机不抢；
# 超时后本机作为兜底认领。例外：任务白名单内的远端引擎已全部物理不可达（离线/心跳
# 过期/无 tag/scope 不符）时跳过等待立即兜底（空等无意义）。
# GRAPE_LOCAL_CLAIMER_DELAY=0 可关闭延迟（恢复立即抢的旧行为）。
CLAIM_INTERVAL = 3.0

try:
    CLAIM_BACKSTOP_DELAY = float(os.environ.get("GRAPE_LOCAL_CLAIMER_DELAY", "15"))
except ValueError:
    CLAIM_BACKSTOP_DELAY = 15.0

# ===== Issue #5360：主动触发 claim 拉取（线程安全的唤醒原语） =====
# 调度 sweep 在 900s 硬窗口命中 unclaimed 时会调用 request_claim_now()，把本循环
# 3s 轮询的睡眠提前唤醒，缩短「空闲引擎已存在但 claimer 尚未拉取」的窗口。
# 无运行中的 claimer 循环（纯 worker 部署/单测）时只置标志并返回，不报错。
_WAKE_LOCK = threading.Lock()
_WAKE_LOOP = None
_WAKE_EVENT = None

# Issue #7400：按 runtime_id 的定向唤醒。服务端判死前补偿不直接认领任务——认领
# 后没有执行器会悬空——而是把 bound claim 的 expected 身份（task_id + event_seq）
# 投递给目标引擎：本机 claimer 循环由 request_claim_now 唤醒后自行认领，远端 worker
# 从心跳回执的 wake_claims 取到身份后自行 claim_by_tag_bound/claim_bound 并执行。
# 投递失败按 fail-open 处理（只影响提前拉取，不改判死结论）。
_DIRECTED_WAKE: dict[int, dict] = {}
_DIRECTED_WAKE_TTL_SECONDS = 30.0
# 数值五源（架构守护 MR !4337 B2 Critical，登记：docs/issue-7397/pending-values.md
# 代登记（归属 Issue #7400））：
#   1. 取值来源：Issue #7400 定向唤醒条目 TTL 新增，非既有配置迁移
#   2. 上游约束：本机 claimer 循环 3s 轮询；远端 worker 按心跳周期取走 wake_claims
#   3. 影响面：唤醒投递有效期=值本身（30s 内未消费的定向唤醒过期作废，判死补偿
#      不重试；过期后只能等 900s 硬窗口 sweep 兜底）
#   4. 回退路径：env GRAPE_LOCAL_CLAIMER_WAKE_TTL 可覆盖（默认保留现值 30）
#   5. 定案证据：<undecided: 需要 worker 心跳间隔分布（p99）与判死补偿触发频率实测
#      来收敛（窗口过短心跳慢的 worker 错过唤醒，过长则条目在内存里滞留更久）>
# 定向唤醒表容量上限（架构守护 MR !4337 第 2 轮 B2 Critical）：字典只能涨不能缩
# 时（全部条目都未过期），旧实现只在超 4096 后清过期条目、清不掉就放任无限增长，
# 长期运行内存泄漏。数值五源（登记：docs/issue-7397/pending-values.md 代登记，
# 归属 Issue #7400）：
#   1. 取值来源：Issue #7400 定向唤醒表容量上限新增，非既有配置迁移
#   2. 上游约束：正常态条目 30s TTL 内被心跳消费，存量应远小于 4096；容量只在
#      心跳全线停摆的异常态触底
#   3. 影响面：表大小上限=值本身（超限按最旧优先真淘汰，即使未过期；被淘汰的
#      唤醒等 900s 硬窗口 sweep 兜底，不重试）
#   4. 回退路径：env GRAPE_DIRECTED_WAKE_CAPACITY 可覆盖（默认保留现值 4096）
#   5. 定案证据：<undecided: 需要注册引擎规模与判死补偿触发频率实测来收敛
#      （容量过小正常唤醒被挤掉，过大则异常态滞留内存更多）>
_DIRECTED_WAKE_CAPACITY = 4096


def _directed_wake_capacity() -> int:
    """定向唤醒表容量上限（GRAPE_DIRECTED_WAKE_CAPACITY 可覆盖，默认 4096）。"""
    return env_positive_int("GRAPE_DIRECTED_WAKE_CAPACITY",
                            _DIRECTED_WAKE_CAPACITY)


def _directed_wake_ttl_seconds() -> float:
    """定向唤醒条目 TTL（GRAPE_LOCAL_CLAIMER_WAKE_TTL 可覆盖，默认 30s）。"""
    return env_positive_float("GRAPE_LOCAL_CLAIMER_WAKE_TTL",
                              _DIRECTED_WAKE_TTL_SECONDS)



def request_claim_now() -> bool:
    with _WAKE_LOCK:
        _loop = _WAKE_LOOP
        _event = _WAKE_EVENT
    if _loop is None or _event is None:
        return False
    try:
        _loop.call_soon_threadsafe(_event.set)
    except Exception as _e:
        log.debug(f"local_claimer: wake request failed: {_e}")
        return False
    return True


def _register_directed_claim(runtime_id, task_id: str = "", event_seq: int = 0,
                             tag: str = "") -> bool:
    """登记一条定向唤醒，并尽力提前唤醒本机 claimer 循环。

    返回是否登记成功（runtime_id 合法）；本机加唤醒失败只影响提前拉取，远端
    worker 仍会从下一次心跳回执取到该条目，故不以 request_claim_now 结果为准。
    """
    try:
        _rid = int(runtime_id)
    except (TypeError, ValueError):
        _rid = 0
    if _rid > 0:
        _now = time.monotonic()
        with _WAKE_LOCK:
            _DIRECTED_WAKE[_rid] = {
                "ts": _now,
                "task_id": str(task_id or ""),
                "event_seq": int(event_seq or 0),
                "tag": str(tag or ""),
            }
            _cap = _directed_wake_capacity()
            if _cap < 1:
                _cap = 1
            if len(_DIRECTED_WAKE) > _cap:
                # 超容量按最旧优先真淘汰（即使未过期）：被淘汰的唤醒不重试，
                # 等 900s 硬窗口 sweep 兜底（同过期语义）。
                _overflow = len(_DIRECTED_WAKE) - _cap
                _oldest = sorted(_DIRECTED_WAKE.items(),
                                 key=lambda _kv: _kv[1].get("ts", 0))[:_overflow]
                for _k, _ in _oldest:
                    _DIRECTED_WAKE.pop(_k, None)
    request_claim_now()
    return _rid > 0


def request_claim_for_runtime(runtime_id) -> bool:
    """Issue #7400：定向唤醒目标引擎（不带任务身份，仅请求尽快拉取）。"""
    return _register_directed_claim(runtime_id)


def request_bound_claim_for_runtime(runtime_id, task_id: str, event_seq: int,
                                    tag: str = "") -> bool:
    """Issue #7400：把一条 bound claim 请求投递给目标引擎。

    服务端补偿不直接认领（认领后无执行器会悬空），而是下发 expected 身份，由引擎
    在同一原子 claim 里自行认领并执行；本机唤醒 claimer 循环，远端随心跳下发。
    """
    return _register_directed_claim(runtime_id, task_id, event_seq, tag)


def take_directed_wake(runtime_ids) -> list[dict]:
    """消费并返回仍在 TTL 内的定向唤醒条目（心跳回执用）。

    每条含 ``runtime_id`` / ``task_id`` / ``event_seq`` / ``tag``。一次性语义：
    读取即清除，避免同一唤醒在后续心跳里无限重复；过期标记顺带清理。
    """
    if not runtime_ids:
        return []
    _now = time.monotonic()
    _out: list[dict] = []
    with _WAKE_LOCK:
        _cutoff = _now - _directed_wake_ttl_seconds()
        for _k, _v in list(_DIRECTED_WAKE.items()):
            if _v.get("ts", 0) < _cutoff:
                _DIRECTED_WAKE.pop(_k, None)
        for _raw in runtime_ids:
            try:
                _rid = int(_raw)
            except (TypeError, ValueError):
                continue
            _entry = _DIRECTED_WAKE.pop(_rid, None)
            if _entry is None:
                continue
            if (_now - _entry.get("ts", 0)) > _directed_wake_ttl_seconds():
                continue
            _out.append({
                "runtime_id": _rid,
                "task_id": _entry.get("task_id", ""),
                "event_seq": _entry.get("event_seq", 0),
                "tag": _entry.get("tag", ""),
            })
    return _out


async def _wait_next_claim_cycle() -> None:
    _timeout = CLAIM_INTERVAL + random.uniform(0, 1)
    with _WAKE_LOCK:
        _event = _WAKE_EVENT
    if _event is None:
        await asyncio.sleep(_timeout)
        return
    try:
        await asyncio.wait_for(_event.wait(), timeout=_timeout)
    except (asyncio.TimeoutError, TimeoutError):
        pass
    finally:
        _event.clear()


def _claimer_enabled() -> bool:
    return os.environ.get("GRAPE_LOCAL_CLAIMER", "1").strip().lower() in ("1", "true", "yes", "on")

def _claimer_allow_queue() -> bool:
    from src.domains.runtime.engine.takeover_window import allow_queue_enabled
    return allow_queue_enabled()


def _local_direct_engine_ids() -> list[int]:
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    if disable_recognize_local_engine():
        return []
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            rows = c.execute(
                "SELECT id FROM agent_runtimes "
                "WHERE status='online' AND credential_id=0 AND scope='global' "
                "ORDER BY CASE name WHEN 'opencode' THEN 0 WHEN 'codearts' THEN 1 ELSE 2 END, id"
            ).fetchall()
        return [int(r[0]) for r in rows]
    except Exception as e:
        log.warning(f"local_claimer: engine discovery failed: {e}")
        return []

def _engine_tags(runtime_id: int) -> list[str]:
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            rows = c.execute(
                "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1 "
                "AND (tag!='' OR tag='all')", (runtime_id,)).fetchall()
        tags = [r[0] for r in rows if r[0]]
        # 'all' 已覆盖全部 pool_tag；普通引擎只带精确 tag
        return tags if tags else ["all"]
    except Exception as e:
        log.warning(f"local_claimer: tags query failed for {runtime_id}: {e}")
        return []

def _task_age_seconds(task: dict) -> float:
    created = (task.get("created_at") or "").strip()
    if not created:
        return CLAIM_BACKSTOP_DELAY + 1.0
    try:
        from src.domains.runtime.engine.health import parse_dt
        ts = parse_dt(created)
        if ts is not None:
            import time as _time
            return max(0.0, _time.time() - ts)
    except Exception:
        pass
    return CLAIM_BACKSTOP_DELAY + 1.0

def _remote_claimants_reachable(task: dict) -> bool:
    import json as _json
    from src.kernel.session_manager import db, db_lock
    _tag = (task.get("pool_tag") or task.get("agent_type") or "").strip()
    _repo = task.get("repo_key") or ""
    _uid = task.get("user_id") or 0
    _pe = (task.get("pool_engine_ids") or "").strip()
    try:
        with db_lock:
            c = db.cursor()
            if _pe:
                try:
                    allowed = _json.loads(_pe)
                except Exception:
                    return True
                remote_ids = [e for e in allowed if e and int(e) not in _local_direct_engine_ids()]
                if not remote_ids:
                    return False
                from src.domains.runtime.engine.service import _check_pool_engines_reachable
                return bool(_check_pool_engines_reachable(remote_ids, _tag, _repo, task_user_id=str(_uid or "")))
            # 全广播：全站有没有在线远端 worker（心跳新鲜）
            c.execute(
                "SELECT COUNT(*) FROM agent_runtimes ar "
                "LEFT JOIN runtime_credentials rc ON rc.id=ar.credential_id "
                "WHERE ar.credential_id>0 AND ar.status='online' AND ar.healthy=1 "
                "AND ar.last_seen_at IS NOT NULL AND ar.last_seen_at!=''")
            n = c.fetchone()
            if n and (n[0] or 0) > 0:
                # 有在线远端，但心跳新鲜度逐行判断（SQL 表达复杂，逐行复用 parse_dt）
                c.execute(
                    "SELECT ar.id, ar.last_seen_at FROM agent_runtimes ar "
                    "LEFT JOIN runtime_credentials rc ON rc.id=ar.credential_id "
                    "WHERE ar.credential_id>0 AND ar.status='online' AND ar.healthy=1 "
                    "AND ar.last_seen_at IS NOT NULL AND ar.last_seen_at!='' LIMIT 20")
                import time as _time
                from src.domains.runtime.engine.health import parse_dt
                from src.domains.runtime.engine.service import _RUNTIME_STALE_SECONDS
                for r in c.fetchall():
                    ts = parse_dt(r[1] or "")
                    if ts is None or _time.time() - ts <= _RUNTIME_STALE_SECONDS:
                        return True
                return False
            return False
    except Exception as e:
        log.warning(f"local_claimer: remote reachability check failed: {e}")
        return True

def _backstop_should_yield(task: dict) -> bool:
    if CLAIM_BACKSTOP_DELAY <= 0:
        return False
    if _task_age_seconds(task) >= CLAIM_BACKSTOP_DELAY:
        return False
    return _remote_claimants_reachable(task)

def _engine_busy(runtime_id: int) -> bool:
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT COUNT(*) FROM agent_tasks "
                "WHERE runtime_id=? AND status IN ('running','dispatched','pending_self_report')",
                (runtime_id,))
            r = c.fetchone()
            c.execute("SELECT max_concurrent FROM agent_runtimes WHERE id=?", (runtime_id,))
            m = c.fetchone()
        if m and m[0]:
            return (r[0] or 0) >= (m[0] or 0)
        return False
    except Exception:
        return True

def _obs_key_from_skill_files(skill_files, skill: str) -> str:
    if not skill_files:
        return ""
    try:
        data = json.loads(skill_files) if isinstance(skill_files, str) else skill_files
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    entry = data.get(skill) if skill else None
    if entry is None and not skill and len(data) == 1:
        entry = next(iter(data.values()))
    if isinstance(entry, dict):
        return str(entry.get("__obs_key__") or "")
    return ""


def _rebuild_evt_from_task(task: dict) -> dict:
    evt: dict = {
        "repo_key": task.get("repo_key") or "",
        "issue_id": task.get("issue_id") or "",
        "type": task.get("event_type") or "",
        "account": task.get("account") or "",
        "repository": (task.get("repo_key") or "").split(":", 1)[-1],
    }
    # Issue #4555：附件派发清单随任务行恢复，direct 侧据此物化到 {ws}/attachments/。
    # str/list 兼容解析复用 attachment_materialize.parse_attachments，避免口径漂移。
    from src.domains.runtime.engine.attachment_materialize import parse_attachments
    _att_parsed = parse_attachments(task.get("attachments"))
    if _att_parsed:
        evt["attachments"] = _att_parsed
    # Issue #3914 B：技能标识桥接。direct 用的 evt 由本函数重建（入队那份 dict 不入库），
    # 不桥接 _skill_id → _materialize_direct_workdir 退化为「按名找官方目录」→ #617
    # 官方检查器兜底 → #887 门禁按「本地缓存残留」误拒（[skill_mismatch]，QA 随机断链）。
    # 桥接必须落在这里（入队处补 evt 无效）：skill_id>0 → 权威 id + 解析路径；
    # 存量行 id=0 → 名字降级 + 任务行 __obs_key__ 取包桥（见 _obs_key_from_skill_files）。
    _skill = task.get("skill") or ""
    _sid = int(task.get("skill_id") or 0)
    # Issue #6523：soul 桥接——任务行 env_extra（加密信封）快照存有 GRAPE_SOUL_NODE
    # （#5999 入队时写入）。direct 认领重建 evt 时若不桥接 soul 标记，
    # is_soul_only_task(evt) 恒 False → CLI 命令卡物化（职责全集卡+prompt 指针行）不触发。
    # soul 正文不入 evt（prompt 已复用任务行原稿）；此处只补认领侧的判定标记。
    try:
        from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
        _ee_raw = task.get("env_extra") or ""
        _env_extra = decrypt_env_extra(_ee_raw, task_id=str(task.get("id") or "")) or {}
        if str(_env_extra.get("GRAPE_SOUL_NODE") or "") == "1" and not _skill.strip():
            # 只桥接判定标记：is_soul_only_task 走 evt['GRAPE_SOUL_NODE'] 通道即命中；
            # prompt 复用任务行原稿（含 Soul 段），无需正文。
            evt["GRAPE_SOUL_NODE"] = "1"
    except Exception as _se_b:
        log.warning(f"local_claimer: soul env_extra bridge failed: {_se_b}")
    if _sid:
        evt["_skill_id"] = _sid
        try:
            from src.domains.mgmt.public import get_skill_path
            _sp = get_skill_path(_sid) or ""
        except Exception as _spe:
            _sp = ""
            log.warning(f"local_claimer: skill path resolve failed for sid={_sid}: {_spe}")
        evt["_skill_path"] = _sp or _skill
    elif _skill:
        evt["_skill_path"] = _skill
    _okey = _obs_key_from_skill_files(task.get("skill_files"), _skill)
    if _okey:
        evt["_skill_obs_key"] = _okey
    # Issue #5984：PR 订阅目标场景在入队时已解析并写入 agent_tasks.env_extra
    # （worker 路径直接消费）。本机 direct 认领从任务快照恢复场景字段，避免
    # 重建 evt 丢失 _pr_sub_scene_id/_pr_target_scene* 导致 TARGET_SCENE_ID 恒缺失。
    _stored_env = task.get("env_extra")
    if isinstance(_stored_env, str) and _stored_env:
        try:
            _stored_env = json.loads(_stored_env)
        except Exception:
            _stored_env = {}
    if isinstance(_stored_env, dict) and _stored_env.get("TARGET_SCENE_ID"):
        evt["_pr_sub_scene_id"] = str(_stored_env.get("GRAPE_SCENE_ID") or "")
        evt["_pr_target_scene_id"] = str(_stored_env.get("TARGET_SCENE_ID") or "")
        evt["_pr_target_scene_name"] = str(_stored_env.get("TARGET_SCENE") or "")
        evt["_pr_target_scene_resolved"] = True
    seq = task.get("event_seq") or 0
    if not seq:
        return evt
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT event_type, source, actor, payload, title FROM events WHERE seq=?",
                (seq,))
            r = c.fetchone()
        if r:
            evt["type"] = r[0] or evt.get("type", "")
            evt["source"] = r[1] or ""
            evt["actor"] = r[2] or ""
            try:
                evt["payload"] = json.loads(r[3]) if r[3] else {}
            except Exception:
                evt["payload"] = {}
            if r[4]:
                evt["title"] = r[4]
    except Exception as e:
        log.warning(f"local_claimer: evt rebuild failed for seq={seq}: {e}")
    return evt

def _yield_claimed_backstop(claimed: dict) -> tuple:
    from src.kernel.session_manager import db, db_lock
    _yid = claimed.get("id") or ""
    _yseq = claimed.get("event_seq") or 0
    with db_lock:
        c = db.cursor()
        # 回滚任务为无主池任务（claim 已置 running + 占用本机 runtime_id）
        # Issue #3635：回滚回 queued 同步刷新 900s 硬窗口计时基线。
        from src.domains.runtime.engine.service import _queued_baseline_set_fragment
        _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
        c.execute(
            "UPDATE agent_tasks SET status='queued', runtime_id=0, started_at=NULL"
            + _qbs_sql + " WHERE id=? AND status='running'", _qbs_param + (_yid,))
        # 还原 claim 的副作用：事件回 pending、runtime 清空（留给真正认领方回写）
        if _yseq:
            c.execute(
                "UPDATE events SET status='pending', runtime='' "
                "WHERE seq=? AND status='running'", (_yseq,))
        # busy_slots 是展示快照，方案 D 有 recalc/兜底，无需精确还原
        db.commit()
    return _yid, _yseq


async def _execute_claimed_locally(task: dict, rid: int):
    from src.domains.runtime.engine.direct_executor import _execute_agent, start_direct_agent
    from src.domains.runtime.engine.engine_select import engine_name
    from src.domains.runtime.engine.instances import runtime_instance_name

    evt = _rebuild_evt_from_task(task)
    backend = engine_name(rid) or runtime_instance_name(rid) or ""
    seq = task.get("event_seq") or 0
    tid = task.get("id") or ""
    log.info(f"local_claimer: executing task={tid} seq={seq} agent={task.get('agent_type')} "
             f"engine={rid}({runtime_instance_name(rid)})")
    await asyncio.to_thread(
        start_direct_agent, _execute_agent,
        (task.get("repo_key") or "", seq, task.get("agent_type") or "", backend,
         task.get("skill") or "", evt, rid, tid))

async def _claim_deterministic_locally(rid: int) -> dict | None:
    from src.domains.runtime.engine.service import claim
    # positional-arg 修复（2026-11-25 实证）：claim 签名在 #520 插入 expected_task_id/
    # expected_event_seq 后，原先对 claim 的位置布尔调用（第二参传 True）错位传给
    # expected_task_id → bound 分支 `WHERE id=True AND event_seq=NULL` 恒空 →
    # 本机直连引擎绑定的 queued 任务确定性认领全链失效（task queued 到判死无人执行）。
    # 必须且只能 keyword 传参 deterministic_only=True（守卫见
    # tests/runtime/test_local_claimer_deterministic_arg.py）。
    try:
        task = await asyncio.to_thread(claim, rid, deterministic_only=True)
    except TypeError:
        # 兼容：老版本 service.claim 无 deterministic_only 形参（不应出现，防御性回退）
        task = await asyncio.to_thread(claim, rid)
        if task and int(task.get("runtime_id") or 0) != rid:
            return None
    return task

def _touch_direct_engines(ids: list) -> int:
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    if disable_recognize_local_engine():
        return 0
    if not ids:
        return 0
    _ids = [int(x) for x in ids if x]
    if not _ids:
        return 0
    ph = ",".join("?" for _ in _ids)
    now_iso = datetime.now(timezone.utc).isoformat()
    sql = f"UPDATE agent_runtimes SET last_seen_at=? WHERE id IN ({ph})"
    from src.kernel import db_registry as _dbr
    try:
        if _dbr.uses_own_dsn("runtime"):
            conn = _dbr.new_connection("runtime", autocommit=True)
            try:
                cur = conn.cursor().execute(sql, [now_iso] + _ids)
                return int(getattr(cur, "rowcount", 0) or 0)
            finally:
                try:
                    conn.close()
                except Exception as _ce:
                    log.debug(f"presence touch close failed: {_ce}")
    except Exception as _de:
        log.debug(f"presence touch via domain connection failed, falling back: {_de}")
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            cur = db.cursor().execute(sql, [now_iso] + _ids)
            db.commit()
            return int(getattr(cur, "rowcount", 0) or 0)
    except Exception as _e:
        log.debug(f"presence touch failed: {_e}")
        return 0


async def _local_claimer_loop_impl():
    log.info("Local claimer loop started (3s interval) — local direct engines now "
             "first-class broadcast claimers (see local-claimer-first-class-broadcast-design.md)")
    _disabled_logged = False
    _last_presence = 0.0
    _PRESENCE_INTERVAL = float(os.environ.get("GRAPE_LOCAL_PRESENCE_INTERVAL", "15"))
    while True:
        # 在线态刷新：直连引擎没有 agent 进程，last_seen 原先只随「探测」写（90-130s 一次），
        # 服务端按心跳间隔判活，于是它们在监控里显得「心跳很慢」（实测 336s/190s）。
        # 这里每 15s 轻量 touch 一次（纯 UPDATE，不做探测），探测节奏保持不变。
        try:
            _now_ts = asyncio.get_running_loop().time()
            if _now_ts - _last_presence >= _PRESENCE_INTERVAL:
                _last_presence = _now_ts
                _ids = await asyncio.to_thread(_local_direct_engine_ids)
                if _ids:
                    await asyncio.to_thread(_touch_direct_engines, _ids)
        except Exception as _pe:
            log.debug(f"local presence touch failed: {_pe}")
        if not _claimer_enabled():
            if not _disabled_logged:
                log.info("Local claimer disabled at runtime (GRAPE_LOCAL_CLAIMER=0) — "
                         "local direct engines stop claiming until re-enabled")
                _disabled_logged = True
            await asyncio.sleep(CLAIM_INTERVAL)
            continue
        _disabled_logged = False
        try:
            from src.domains.runtime.engine.service import claim_by_tag
            # Issue #4360：请求级 allow_queue 只负责创建 hold 占位；本机是否接管
            # 由环境开关 GRAPE_ALLOW_QUEUE_TAKEOVER 控制（默认关，循环内热读取）。
            # 远端 worker 恒用默认 allow_queue=False，placeholder 对其不可见。
            _allow_queue = _claimer_allow_queue()
            # 本循环跑在事件循环里：所有同步 DB 访问（引擎发现/满载查询/打标签/让位判定
            # 与回滚）都必须进线程池，否则一条慢查询就把 loop 卡住 —— worker 心跳随之停发，
            # 引擎被判失联、健康分强制 0（py-spy 实证 MainThread 停在
            # _local_direct_engine_ids 的 pymysql 调用）。
            for rid in await asyncio.to_thread(_local_direct_engine_ids):
                if await asyncio.to_thread(_engine_busy, rid):
                    continue
                # Phase 3（#699）：先做确定性认领（runtime_id 绑定本机的 queued 任务，
                # 对应原 direct 即时执行路径的入队化；不进 backstop 窗口）
                _det_claimed = await _claim_deterministic_locally(rid)
                claimed = _det_claimed
                if not claimed:
                    for tag in await asyncio.to_thread(_engine_tags, rid):
                        # 与远端 worker 完全相同的认领入口（含白名单/健康分/满载/守卫全套检查）
                        task = await asyncio.to_thread(claim_by_tag, tag, rid, allow_queue=_allow_queue)
                        if task:
                            claimed = task
                            break
                if claimed:
                    # 兜底守卫（local-claimer-backstop-design）：窗口期内且仍有可达的
                    # 远端认领方 → 放弃本次认领，让远端 worker 先拿。
                    # 确定性认领（任务已绑定本引擎，远端不会领）不进让位窗口。
                    # 放弃方式：把任务状态回滚 queued（claim 已把它置为 running 并占用本机
                    # runtime_id），恢复为无主池任务，等下一轮再评估。
                    if not _det_claimed and await asyncio.to_thread(_backstop_should_yield, claimed):
                        try:
                            _yid, _yseq = await asyncio.to_thread(_yield_claimed_backstop, claimed)
                            log.info(f"local_claimer: backstop yielded task={_yid} "
                                     f"(age={_task_age_seconds(claimed):.0f}s < {CLAIM_BACKSTOP_DELAY:.0f}s, "
                                     f"remote claimant reachable)")
                        except Exception as _ye:
                            log.warning(f"local_claimer: backstop yield failed: {_ye}")
                        continue
                    await _execute_claimed_locally(claimed, rid)
                    break
        except asyncio.CancelledError:
            log.info("Local claimer loop cancelled")
            raise
        except Exception as e:
            log.warning(f"local_claimer loop error: {e}")
        await _wait_next_claim_cycle()


async def local_claimer_loop():
    global _WAKE_LOOP, _WAKE_EVENT
    with _WAKE_LOCK:
        _WAKE_LOOP = asyncio.get_running_loop()
        _WAKE_EVENT = asyncio.Event()
    try:
        await _local_claimer_loop_impl()
    finally:
        with _WAKE_LOCK:
            _WAKE_LOOP = None
            _WAKE_EVENT = None

def start_local_claimer():
    if not CLAIMER_ENABLED:
        log.info("Local claimer disabled (GRAPE_LOCAL_CLAIMER=0) — local direct engines "
                 "do NOT participate in broadcast claiming")
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        log.warning("local_claimer: no running event loop, not started")
        return None
    # 幂等：已存在同协程任务则不重复启动
    for t in asyncio.all_tasks(loop):
        coro = t.get_coro()
        if coro is not None and getattr(coro, "__qualname__", "") == local_claimer_loop.__qualname__ and not t.done():
            return t
    task = loop.create_task(local_claimer_loop(), name="local-claimer")
    return task

"""本机 direct 引擎一等认领器（Local Claimer）。

设计文档：docs/weekly-07/local-claimer-first-class-broadcast-design.md

plugin 广播模式下，本机 direct 引擎（credential_id=0）此前不是认领者——
依赖方案B/方案A的"入队即 self-run"兜底，绕过 pool_engine_ids 白名单，
造成 2026-10-14 pvs-zombies-demo2 issue #4 全链路跑错引擎事故。

本模块让本机引擎成为与远端 worker 完全同级的认领者：
- 直接调用 service.claim_by_tag(tag, runtime_id)——tag 匹配、scope 隔离、
  引擎满槽、pool_engine_ids 白名单、健康分拦截、会话引擎守卫，全部走
  同一条检查链，不引入任何新认领规则；
- 3s 轮询 + jitter，与 worker 的 claim 节奏一致；
- 认领后复用 direct 执行通道（start_direct_agent + _execute_agent），
  evt 从 events 表按 event_seq 忠实重建（payload/type/actor 落库齐全）。

双主安全：claim_by_tag 的 UPDATE ... WHERE status='queued' 原子性保证
不双跑（谁先 UPDATE 成功谁执行，另一方 rowcount=0 自然放弃）。

开关：GRAPE_LOCAL_CLAIMER（默认开启；关闭时本机引擎不参与广播认领）。
"""
