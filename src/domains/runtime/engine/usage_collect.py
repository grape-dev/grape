"""引擎侧 LLM 用量账本采集(worker 侧)。

设计文档:docs/weekly-07/observability-llm-usage-design.md §3.1

**为什么不是"解析 ACP 事件流"**:实测两个 ACP 引擎的 `usage_update` 都不带计费 token——
hermes 只给 {size, used}(上下文压力),hwcloud 给 {cost, used, size}(有成本、无 input/output 拆分)。
所以只能读各引擎自己的账本:

| 引擎 | 账本 | 语义 | 归属键 |
|---|---|---|---|
| codex | 事件流 `turn.completed.usage` | 每轮**增量** | 进程内 |
| opencode | SQLite `session_message.data.tokens`（旧库回退 `message`） | 每消息**增量** | session_id |
| hermes | SQLite `session_model_usage` | **累计值** | cwd-hash 隔离目录 |
| hwcloud | `<iso>/logs/hwcloud.log` | 每 run**增量** | cwd-hash 隔离目录 |

**增量 vs 累计**:增量源直接 SUM;累计源(hermes)必须在任务开始时记基线、结束时取差值,
否则续接会话会把历史任务的用量重复计入。hwcloud 日志同理——按字节偏移只读本次新增部分。

**读取纪律**:引擎 SQLite 是 WAL 模式(现场有 `-wal`/`-shm` 三件套),进程退出后未 checkpoint
时只读连接可能读不到最新数据 ⇒ 一律**先拷三件套到临时目录再读**,不对现场库开连接。

**失败纪律**:任何异常都降级为"本次无用量",绝不抛给调用方——用量采集不能拖垮任务主链路。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)



def _cwd_hash(cwd: str) -> str:
    return hashlib.md5((cwd or ".").encode()).hexdigest()[:12]


def _home_dir(home: str = "") -> str:
    return (home or "").strip() or os.path.expanduser("~")


def _fmt_home(fn, cwd: str, home: str) -> str:
    return fn(cwd, home=home) if (home or "").strip() else fn(cwd)


def _hermes_iso_home(cwd: str, home: str = "") -> str:
    root = os.path.join(_home_dir(home), ".cache", "hermes-acp-homes")
    return os.path.join(root, _cwd_hash(cwd))


def _hermes_shared_home_fallback(cwd: str) -> bool:
    try:
        from src.domains.runtime.agents.hermes_acp import shared_home_fallback_cwds
        return (cwd or ".") in shared_home_fallback_cwds()
    except Exception:  # noqa: BLE001 - 采集不能因标记缺失而报错
        return False


def _hermes_shared_state_db_path() -> str:
    shared_home = os.path.expanduser(os.environ.get("HERMES_HOME", "~/.hermes"))
    return os.path.join(shared_home, "state.db")


def _hermes_state_db_paths(cwd: str, include_shared: bool = False, home: str = "") -> List[str]:
    paths = [os.path.join(_fmt_home(_hermes_iso_home, cwd, home), "state.db")]
    shared = _hermes_shared_state_db_path()
    if not (home or "").strip() and (include_shared or _hermes_shared_home_fallback(cwd)) \
            and shared not in paths:
        paths.append(shared)
    return paths


def _hwcloud_iso_home(cwd: str, home: str = "") -> str:
    root = os.path.join(_home_dir(home), ".cache", "hwcloud-acp-homes")
    return os.path.join(root, _cwd_hash(cwd))


def _opencode_db_path() -> str:
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(data_home, "opencode", "opencode.db")


def _open_sqlite_readonly(path: str, workdir: str, copy_max_mb: int = 64) -> Optional[sqlite3.Connection]:
    if not os.path.exists(path):
        return None
    try:
        size_mb = os.path.getsize(path) / (1024 * 1024)
    except OSError:
        return None

    if size_mb > copy_max_mb:
        try:
            return sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except Exception as e:
            log.warning(f"usage_collect: direct readonly open failed {path}: {e}")

    base = os.path.join(workdir, os.path.basename(path))
    try:
        shutil.copy2(path, base)
        for suffix in ("-wal", "-shm"):
            if os.path.exists(path + suffix):
                shutil.copy2(path + suffix, base + suffix)
        return sqlite3.connect(f"file:{base}?mode=ro", uri=True)
    except FileNotFoundError as e:
        # Issue #3904：回退共享 home 时 overlay 目录被删，探测与复制之间的竞态必然
        # 触发 ENOENT —— 这是既知降级形态，不该逐任务刷 WARNING。
        log.info(f"usage_collect: state.db vanished before copy {path}: {e}")
        return None
    except Exception as e:
        log.warning(f"usage_collect: copy/open sqlite failed {path}: {e}")
        return None


def _aishell_sessions_dir_key(cwd: str) -> str:
    return "--" + re.sub(r"[:/\\]+", "-", cwd.strip("/\\")).strip("-") + "--"


def _aishell_records_so_far(cwd: str, session_id: str) -> int:
    try:
        return len(parse_aishell_session_usage(cwd, session_id))
    except Exception:
        return 0


def _aishell_session_path(cwd: str, session_id: str, home: str = "",
                          sessions_root: str = "") -> str:
    if not cwd or not session_id:
        return ""
    root = sessions_root or os.path.join(_home_dir(home), ".aishell", "sessions")
    return os.path.join(root, _aishell_sessions_dir_key(cwd), session_id,
                        "session.v4.jsonl.zstd")


def parse_aishell_session_usage(cwd: str, session_id: str,
                                sessions_root: str = "",
                                session_file: str = "") -> List[Dict[str, Any]]:
    if not cwd or not session_id:
        return []
    import os as _os
    home = sessions_root or _os.path.expanduser("~/.aishell/sessions")
    # 目录键规则（实测 ~/.aishell/sessions 样本 + QA #1230 R1 纯字符串推导实锤）：
    # '--' + 去首尾分隔符、'/' ':' '\\' 全部折叠为 '-' + '--'
    # 例：/tmp → --tmp--；/home/dev/project → --home-dev-project--；
    #     C:\Users\dev\AppData\Local\Temp\task-1 → --C-Users-dev-AppData-Local-Temp-task-1--
    #     （引擎侧 ':\' 折叠为单个 '-'——旧两候选分别残留 ':' 或 '\' 均不命中，
    #      Windows worker 账本恒空且静默，R1 已由 QA 字符串复现实证）
    dir_key = _aishell_sessions_dir_key(cwd)
    path = session_file or _os.path.join(home, dir_key, session_id, "session.v4.jsonl.zstd")
    if not _os.path.isfile(path):
        return []
    data = None
    # 三级依赖：zstandard 包
    try:
        import zstandard
        with open(path, "rb") as fh:
            # stream_reader 借用 fh（closefd 行为不保证）——显式 with 兜底释放，
            # 防每任务一泄漏累积成 EMFILE（#1982 同族风险面）
            data = zstandard.ZstdDecompressor().stream_reader(fh).read()
    except ImportError:
        pass
    except Exception as e:
        log.warning(f"usage_collect: zstandard read failed ({path}): {e}")
        return []
    if data is None:
        # 二级：zstd CLI
        import subprocess as _sp
        try:
            # timeout=30：CLI 解压预算对齐仓内既有 subprocess 读取先例（repogit.py:79
            # / agent.py:2097 / event_pipeline.py:4173 均为 timeout=30）——会话文件
            # <1MB，正常 <1s，30s 仅兜底 NFS/冷盘极端场景
            zcli = _sp.run(["zstd", "-dc", path], capture_output=True, timeout=30)
        except (FileNotFoundError, _sp.SubprocessError) as _cli_e:
            # I-1：zstandard 包缺失且系统无 zstd CLI——依赖缺失是关键诊断信息，
            # 专用告警（避免被 finish() 通用 except 折叠成一条 "finish failed"）
            log.warning("usage_collect: no zstd backend available (zstandard pkg "
                        "missing, 'zstd' CLI unavailable: %s) — aishell-dsh usage "
                        "gap is explicit, install one of them to enable the parse "
                        "track" % _cli_e)
            return []
        if zcli.returncode != 0:
            log.warning("usage_collect: no zstd backend (zstandard pkg missing and "
                        "'zstd' CLI failed rc=%d) — aishell-dsh usage gap is explicit" % zcli.returncode)
            return []
        data = zcli.stdout
    try:
        text = data.decode("utf-8", "replace")
    except Exception:
        return []

    out: List[Dict[str, Any]] = []

    def _walk(o):
        if isinstance(o, dict):
            if isinstance(o.get("inputTokens"), (int, float)) or isinstance(o.get("outputTokens"), (int, float)):
                try:
                    inp = int(o.get("inputTokens", 0) or 0)
                    otp = int(o.get("outputTokens", 0) or 0)
                    tot = int(o.get("totalTokens", 0) or 0) or (inp + otp)
                    out.append({"input": inp, "output": otp,
                                "cache_read": int(o.get("cacheReadTokens", 0) or 0),
                                "total": tot})
                except (TypeError, ValueError):
                    pass
                return
            for v in o.values():
                _walk(v)
        elif isinstance(o, list):
            for v in o:
                _walk(v)

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            _walk(json.loads(line))
        except Exception:
            continue
    return out


_TOKEN_FIELDS = ("input", "output", "cache_read", "cache_write", "reasoning")

#: 云沙箱但沙箱 home 尚未解析出来时的占位 home —— **绝不回落到主机 `~`**：
#: 主机上的引擎账本（`~/.hermes/state.db` 等）属于别的运行，读进来会冒充本次用量。
_CLOUD_HOME_UNKNOWN = "/__unknown_sandbox_home__"


def _has_usage(rec: Dict[str, Any]) -> bool:
    for key in _TOKEN_FIELDS:
        raw = rec.get(key)
        if raw is None or raw == "":
            continue
        try:
            if int(raw):
                return True
        except (TypeError, ValueError):
            return True
    return bool(rec.get("cost_usd"))


class UsageCollector:

    EXPORT_HWCLOUD_LOG = "hwcloud.log"
    EXPORT_AISHELL_SESSION = "aishell-session.v4.jsonl.zstd"

    def __init__(self, engine: str, cwd: str = "", session_id: str = "",
                 opencode_db: str = "", sandbox_home: str = "", cloud: bool = False):
        self.engine = (engine or "").strip().lower()
        self.cwd = cwd or ""
        self.session_id = session_id or ""
        self.opencode_db = opencode_db or _opencode_db_path()
        self.sandbox_home = (sandbox_home or "").strip()
        self.cloud = bool(cloud)

        self._started = False
        self._baseline: Dict[str, Any] = {}
        self._fed: List[Dict[str, Any]] = []
        self._turn = 0
        self._tmpdir: Optional[str] = None
        self._exported: Dict[str, str] = {}


    def _home(self) -> str:
        if self.sandbox_home:
            return self.sandbox_home
        return _CLOUD_HOME_UNKNOWN if self.cloud else os.path.expanduser("~")

    def _ledger_home_kw(self) -> str:
        return self._home() if (self.cloud or self.sandbox_home) else ""

    def _usage_mode(self) -> str:
        from src.domains.runtime.engine.descriptor import get_registry
        return get_registry().usage_mode(self.engine)

    def start(self) -> None:
        self._started = True
        try:
            # [B5] 账本分派模式来自 descriptor（alias 归一：aishell→hwcloud）；
            # 键语义随基线 #3904/M1 对齐：hermes 落 hermes_by_path（路径快照，回退后
            # finish 仍对同一本账），aishell-dsh 落水位键 aishell_dsh_records。
            mode = self._usage_mode()
            if mode == "hermes_cumulative":
                self._baseline = {"hermes_by_path": self._hermes_snapshot()}
            elif mode == "hwcloud_offset":
                self._baseline = {"hwcloud": self._hwcloud_offset()}
            elif mode == "opencode_watermark":
                self._baseline = {"opencode": self._opencode_watermark()}
            elif mode == "aishell_dsh_watermark":
                self._baseline = {"aishell_dsh_records": _aishell_records_so_far(self.cwd, self.session_id)}
        except Exception as e:
            log.warning(f"usage_collect: baseline failed engine={self.engine}: {e}")
            self._baseline = {}

    def feed(self, evt_type: str, data: Any) -> Optional[Dict[str, Any]]:
        if evt_type == "usage":
            if not isinstance(data, dict):
                return None
            usage = data
        elif evt_type == "step_finish" and isinstance(data, dict):
            usage = data.get("usage")
            if not isinstance(usage, dict):
                return None
        else:
            return None
        self._turn += 1
        rec = dict(usage)
        rec["turn"] = self._turn
        self._fed.append(rec)
        return rec

    def _fed_records(self) -> List[Dict[str, Any]]:
        by_turn: Dict[Any, Dict[str, Any]] = {}
        for rec in self._fed:
            if not _has_usage(rec):
                continue
            by_turn[rec.get("turn")] = dict(rec)
        return [by_turn[k] for k in sorted(by_turn, key=lambda t: (t is None, t or 0))]

    @staticmethod
    def _tier_mark(recs: List[Dict[str, Any]], tier: str) -> List[Dict[str, Any]]:
        out = []
        for r in recs:
            if isinstance(r, dict) and not r.get("_tier"):
                r = dict(r)
                r["_tier"] = tier
            out.append(r)
        return out

    def _prefer_fed(self, ledger_recs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        fed = self._fed_records()
        if fed:
            return self._tier_mark(fed, "fed")
        return self._tier_mark(ledger_recs, "ledger")

    def _prefer_ledger(self, ledger_recs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if ledger_recs:
            return self._tier_mark(ledger_recs, "ledger")
        return self._tier_mark(self._fed_records(), "fed")

    def finish(self, session_id: str = "") -> List[Dict[str, Any]]:
        if session_id:
            self.session_id = session_id
        try:
            mode = self._usage_mode()
            if mode == "event_stream":
                return self._fed_records()
            if mode == "opencode_watermark":
                return self._prefer_fed(self._opencode_usage())
            if mode == "hermes_cumulative":
                # PR !2367 E2E 裁定：账本优先、直报兜底（_prefer_ledger），三级取数
                # ①state.db diff → ②snake 直报 → ③camel 直报（别名经 _TOKEN_FIELDS 补齐）
                return self._prefer_ledger(self._hermes_usage())
            if mode == "hwcloud_offset":
                return self._prefer_fed(self._hwcloud_usage())
            if mode == "aishell_dsh_watermark":
                # 二期解析轨：session.v4.jsonl.zstd 解析（zstd 三级依赖 + fail-open）。
                # 云沙箱：账本已导出到本机镜像 → 直接按镜像文件解析；resume 场景按
                # start() 水位截取增量（M1）
                recs = parse_aishell_session_usage(
                    self.cwd, self.session_id,
                    session_file=self._exported.get(self.EXPORT_AISHELL_SESSION, ""))
                _skip = int((self._baseline or {}).get("aishell_dsh_records") or 0)
                if _skip > 0:
                    recs = recs[_skip:]
                return self._prefer_fed(recs)
            return []
        except Exception as e:
            log.warning(f"usage_collect: finish failed engine={self.engine}: {e}")
            return self._fed_records()
        finally:
            self._cleanup()


    def ledger_export_specs(self) -> List[Dict[str, str]]:
        specs: List[Dict[str, str]] = []
        try:
            mode = self._usage_mode()
            if mode == "hwcloud_offset":
                specs.append({
                    "mode": mode,
                    "remote_path": self._hwcloud_log_remote(),
                    "local_name": self.EXPORT_HWCLOUD_LOG,
                })
            elif mode == "aishell_dsh_watermark" and self.session_id:
                specs.append({
                    "mode": mode,
                    "remote_path": _aishell_session_path(self.cwd, self.session_id, self._home()),
                    "local_name": self.EXPORT_AISHELL_SESSION,
                })
        except Exception as e:
            log.warning(f"usage_collect: ledger export specs failed engine={self.engine}: {e}")
        return specs

    def accept_exported(self, local_name: str, blob: bytes) -> bool:
        if not local_name or not blob:
            return False
        try:
            path = os.path.join(self._workdir(), "exported", local_name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(bytes(blob))
            self._exported[local_name] = path
            return True
        except Exception as e:
            log.warning(f"usage_collect: accept exported ledger failed ({local_name}): {e}")
            return False

    def _cleanup(self) -> None:
        if self._tmpdir and os.path.isdir(self._tmpdir):
            shutil.rmtree(self._tmpdir, ignore_errors=True)
        self._tmpdir = None

    def _workdir(self) -> str:
        if not self._tmpdir or not os.path.isdir(self._tmpdir):
            self._tmpdir = tempfile.mkdtemp(prefix="grape-usage-")
        return self._tmpdir


    @staticmethod
    def _opencode_message_tables(conn: sqlite3.Connection) -> List[str]:
        """opencode 实际存在的消息账本表。

        opencode 2.x 的 V1Migration 把新消息写入 `session_message`，旧库/升级中的
        库仍可能有数据只在 `message` —— 两张表都读，缺表时自动跳过。
        """
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name IN ('session_message', 'message')").fetchall()
        present = {r[0] for r in rows}
        return [t for t in ("session_message", "message") if t in present]

    def _opencode_watermark(self) -> int:
        """基线 = 全库当前最大 time_created(毫秒)。

        不按 session 取:新会话的 session_id 要跑完才知道,start() 时拿不到。
        用全库水位即可精确圈出"本任务新写入的消息"(opencode 的 time_created 单调递增)。
        Returns:
            最大时间戳；0 表示账本无数据（尚未跑过）；-1 表示查询/结构错误，
            基线不可知——采集必须放弃，否则 0 会被当成"全库都是新消息"。
        """
        conn = _open_sqlite_readonly(self.opencode_db, self._workdir())
        if conn is None:
            return 0
        try:
            watermark = 0
            for table in self._opencode_message_tables(conn):
                row = conn.execute(f"SELECT MAX(time_created) FROM {table}").fetchone()
                watermark = max(watermark, int(row[0] or 0) if row else 0)
            return watermark
        except Exception as e:
            # 表不存在已在 _opencode_message_tables 排除；走到这里是 schema/锁差异，
            # 归零会把迁移来的历史消息全算成本次用量（过量计数），改为声明基线不可知。
            log.error(f"usage_collect: opencode watermark unavailable: {e}")
            return -1
        finally:
            conn.close()

    def _opencode_usage(self) -> List[Dict[str, Any]]:
        """按 session 聚合 assistant / compaction 消息的 tokens(只取基线之后的新消息)。"""
        if not self.session_id:
            return []
        watermark = int((self._baseline or {}).get("opencode") or 0)
        if watermark < 0:
            log.warning("usage_collect: opencode watermark unknown at start; skipping usage"
                        " instead of counting the whole ledger")
            return []
        conn = _open_sqlite_readonly(self.opencode_db, self._workdir())
        if conn is None:
            return []
        try:
            rows: List[tuple] = []
            # 逐表隔离：某张表 schema 缺列时只丢该表，另一张表的消息仍计入。
            for table in self._opencode_message_tables(conn):
                try:
                    if table == "session_message":
                        cur = conn.execute(
                            "SELECT id, data, time_created FROM session_message"
                            " WHERE session_id=? AND type IN ('assistant','compaction')"
                            " AND time_created > ?",
                            (self.session_id, watermark))
                    else:
                        cur = conn.execute(
                            "SELECT id, data, time_created FROM message"
                            " WHERE session_id=? AND time_created > ?",
                            (self.session_id, watermark))
                    rows.extend(cur.fetchall())
                except Exception as e:
                    log.warning(f"usage_collect: opencode read {table} failed: {e}")
            # V1Migration 可能把同一消息复制进两张表，按 id 去重后再按写入时间排序。
            seen = set()
            deduped = []
            for mid, data, ts in rows:
                if mid is not None:
                    if mid in seen:
                        continue
                    seen.add(mid)
                deduped.append((ts, data))
            deduped.sort(key=lambda r: r[0])

            agg: Dict[str, Dict[str, Any]] = {}
            for _ts, data in deduped:
                try:
                    obj = json.loads(data)
                except (TypeError, ValueError):
                    continue
                tk = obj.get("tokens") or {}
                if not tk:
                    continue
                # 2.x 把模型信息收进 data.model.{id,providerID}；1.x 是顶层 modelID。
                model_info = obj.get("model")
                if isinstance(model_info, dict):
                    model = str(model_info.get("id") or model_info.get("modelID") or "")
                    provider = str(model_info.get("providerID") or model_info.get("provider")
                                   or obj.get("providerID") or "")
                else:
                    model = str(obj.get("modelID") or "")
                    provider = str(obj.get("providerID") or "")
                key = model or "unknown"
                a = agg.setdefault(key, {
                    "model": model, "provider": provider,
                    "input": 0, "output": 0, "reasoning": 0,
                    "cache_read": 0, "cache_write": 0, "turn": 0,
                })
                a["input"] += int(tk.get("input") or 0)
                a["output"] += int(tk.get("output") or 0)
                a["reasoning"] += int(tk.get("reasoning") or 0)
                cache = tk.get("cache") or {}
                a["cache_read"] += int(cache.get("read") or 0)
                a["cache_write"] += int(cache.get("write") or 0)
                a["turn"] += 1
                cost = obj.get("cost")
                if isinstance(cost, (int, float)) and cost:
                    a["cost_usd"] = float(cost)
            return [v for v in agg.values() if any(
                v.get(k) for k in ("input", "output", "reasoning", "cache_read", "cache_write"))]
        finally:
            conn.close()


    def _hermes_db_path(self) -> str:
        candidates = _hermes_state_db_paths(self.cwd, home=self._ledger_home_kw())
        db_path = next((p for p in candidates if os.path.exists(p)), "")
        if not db_path:
            log.debug(f"usage_collect: hermes state.db not found (tried {candidates})")
        elif db_path != candidates[0]:
            log.info(f"usage_collect: hermes ledger from shared home {db_path} "
                     f"(overlay missing: {candidates[0]})")
        return db_path

    def _hermes_rows_at(self, db_path: str) -> Dict[str, Dict[str, int]]:
        if not db_path:
            return {}
        conn = _open_sqlite_readonly(db_path, self._workdir())
        if conn is None:
            return {}
        try:
            cur = conn.execute(
                "SELECT session_id, model, COALESCE(task,''), input_tokens, output_tokens,"
                " cache_read_tokens, cache_write_tokens, reasoning_tokens"
                " FROM session_model_usage")
            out: Dict[str, Dict[str, int]] = {}
            for sid, model, task, i, o, cr, cw, rz in cur.fetchall():
                out[f"{sid}|{model}|{task}"] = {
                    "input": int(i or 0), "output": int(o or 0),
                    "cache_read": int(cr or 0), "cache_write": int(cw or 0),
                    "reasoning": int(rz or 0),
                }
            return out
        except Exception as e:
            log.warning(f"usage_collect: hermes read failed: {e}")
            return {}
        finally:
            conn.close()

    def _hermes_rows(self) -> Dict[str, Dict[str, int]]:
        return self._hermes_rows_at(self._hermes_db_path())

    def _hermes_snapshot(self) -> Dict[str, Dict[str, Dict[str, int]]]:
        snapshot: Dict[str, Dict[str, Dict[str, int]]] = {}
        for path in _hermes_state_db_paths(self.cwd, include_shared=True, home=self._ledger_home_kw()):
            if os.path.exists(path):
                snapshot[path] = self._hermes_rows_at(path)
        return snapshot

    def _hermes_usage(self) -> List[Dict[str, Any]]:
        db_path = self._hermes_db_path()
        by_path = (self._baseline or {}).get("hermes_by_path")
        if isinstance(by_path, dict):
            before: Dict[str, Dict[str, int]] = by_path.get(db_path) or {}
        else:
            before = (self._baseline or {}).get("hermes") or {}
        after = self._hermes_rows_at(db_path)
        recs: List[Dict[str, Any]] = []
        for key, cur in after.items():
            base = before.get(key) or {}
            delta = {k: max(int(cur.get(k, 0)) - int(base.get(k, 0)), 0)
                     for k in ("input", "output", "cache_read", "cache_write", "reasoning")}
            if not any(delta.values()):
                continue
            _sid, model, task = (key.split("|", 2) + ["", ""])[:3]
            recs.append({
                "model": model,
                "provider": "",
                "input": delta["input"], "output": delta["output"],
                "cache_read": delta["cache_read"], "cache_write": delta["cache_write"],
                "reasoning": delta["reasoning"],
                # 辅助调用(title_generation 等)按模型归并,但在 source 上留痕可区分
                "_source_suffix": task,
            })
        return recs


    def _hwcloud_log_remote(self) -> str:
        return os.path.join(_fmt_home(_hwcloud_iso_home, self.cwd, self._ledger_home_kw()),
                            "logs", "hwcloud.log")

    def _hwcloud_log(self) -> str:
        exported = self._exported.get(self.EXPORT_HWCLOUD_LOG)
        if exported:
            return exported
        return self._hwcloud_log_remote()

    def _hwcloud_offset(self) -> int:
        try:
            return os.path.getsize(self._hwcloud_log())
        except OSError:
            return 0

    def _hwcloud_usage(self) -> List[Dict[str, Any]]:
        path = self._hwcloud_log()
        offset = int((self._baseline or {}).get("hwcloud") or 0)
        if not os.path.exists(path):
            return []
        if os.path.getsize(path) < offset:
            offset = 0
        agg: Dict[str, Dict[str, Any]] = {}
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                f.seek(offset)
                for line in f:
                    line = line.strip()
                    if not line or "prompt_tokens" not in line:
                        continue
                    try:
                        o = json.loads(line)
                    except ValueError:
                        continue
                    if o.get("msg") != "agent end":
                        continue
                    model = str(o.get("model") or "")
                    key = model or "unknown"
                    a = agg.setdefault(key, {"model": model, "provider": "",
                                             "input": 0, "output": 0, "turn": 0})
                    a["input"] += int(o.get("prompt_tokens") or 0)
                    a["output"] += int(o.get("completion_tokens") or 0)
                    a["turn"] += 1
        except Exception as e:
            log.warning(f"usage_collect: hwcloud log read failed: {e}")
            return []
        return [v for v in agg.values() if v.get("input") or v.get("output")]


def collect_usage(engine: str, cwd: str = "", session_id: str = "",
                  opencode_db: str = "") -> List[Dict[str, Any]]:
    uc = UsageCollector(engine, cwd=cwd, session_id=session_id, opencode_db=opencode_db)
    uc._started = True
    return uc.finish()