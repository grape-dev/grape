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


def _aishell_records_so_far(cwd: str, session_id: str, sessions_root: str = "") -> int:
    """M1 水位：会话文件当前已存在的 usage 记录条数（新文件/解析失败=0）。

    ``sessions_root``：aishell 与 dsh 账本同格式、根不同（`~/.aishell/sessions` /
    `~/.dsh/sessions`），水位按各自根解析。
    """
    try:
        return len(parse_aishell_session_usage(cwd, session_id, sessions_root=sessions_root))
    except Exception:
        return 0


def _aishell_session_path(cwd: str, session_id: str, home: str = "",
                           sessions_root: str = "") -> str:
    """aishell/dsh 会话账本路径（`<root>/<cwd-key>/<sid>/session.v4.jsonl.zstd`）。

    两引擎的账本同源同格式、根不同：aishell 落 `~/.aishell/sessions`，dsh 落
    `~/.dsh/sessions`（`sessions_root` 显式给根；云沙箱场景 home 传沙箱内 home
    （`CloudSandbox.get_home()`）或直接给导出后的镜像根）。
    """
    if not cwd or not session_id:
        return ""
    root = sessions_root or os.path.join(_home_dir(home), ".aishell", "sessions")
    return os.path.join(root, _aishell_sessions_dir_key(cwd), session_id,
                        "session.v4.jsonl.zstd")


def parse_aishell_session_usage(cwd: str, session_id: str,
                                sessions_root: str = "",
                                session_file: str = "") -> List[Dict[str, Any]]:
    """二期解析轨：解析 aishell(dsh) 会话账本 session.v4.jsonl.zstd 的 token 记录。

    落盘路径（实测）：~/.aishell/sessions/--<cwd 每个路径分隔符转 '-' -->--/<sessionId>/
    session.v4.jsonl.zstd；token 记录内嵌于 assistant/message 事件的模型响应
    replayState（字段 inputTokens/outputTokens/totalTokens/cacheReadTokens，实测样本
    issue #16 vod 会话）。每任务独立会话文件——无需基线/watermark，全量解析即本次任务用量。

    zstd 三级依赖（设计 spec §5）：zstandard 包 → zstd CLI → 两者皆缺=显式缺口
    （log.warning + 返回 []，不假装通过）。
    fail-open：文件不存在（任务未产生模型步）、行 JSON 漂移、解码异常——跳过/返回 []，
    不炸采集链。
    Windows 转义形态（:、\、/ 折叠为 '-'）按设计文档 §270 口径实现并由纯字符串用例锁死。

    模型名（Issue #6456）：优先 usage 祖先链最近一层声明的模型标识（modelID/
    modelId/model 依次兜底——v4 字段层级有版本漂移，未钉死单一位置；dsh 事件流
    不带模型名，模型名在账本 `assistant/message.data.message.source.model`）；
    祖先链无声明才回落事件级递归首见值；提取不到时 ``model`` 归一
    ``MODEL_UNKNOWN`` 哨兵（insight 单源常量）。
    ``turn`` 为记录序号（1 起）：台账幂等键 seq 按 (source, model, turn) 生成，
    无 turn 的同模型多记录会撞同一 dedup_key 互相覆盖。

    同一事件内 usage 双写去重：v4 账本把一次响应的 usage 同时落在 ``data.usage``
    与 ``data.stream[].chunk.usage``——单事件内按 token 元组去重（同元组只计一次），
    跨事件不合并（两笔相同开销是真实存在的两次调用）。
    """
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

    def _direct_model(o) -> str:
        """本层 dict 直接声明的模型标识（modelID/modelId/model 依次兜底）。"""
        if not isinstance(o, dict):
            return ""
        for k in ("modelID", "modelId", "model"):
            v = o.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    def _model_of(o) -> str:
        """事件级递归首见的模型标识（usage 祖先链无声明时的回落值）。"""
        m = _direct_model(o)
        if m:
            return m
        if isinstance(o, dict):
            for v in o.values():
                m = _model_of(v)
                if m:
                    return m
        elif isinstance(o, list):
            for v in o:
                m = _model_of(v)
                if m:
                    return m
        return ""

    def _walk(o, model: str, found: List[Dict[str, Any]]):
        """递归提取含 inputTokens 的 usage dict（v4 事件嵌套深，通用提取防漂移）。

        模型归因取 usage 祖先链最近一层声明的 modelID/modelId/model：同事件
        多分支各带各的模型时按各自分支归因，不被迭代序在前、无关分支的首个
        model 键串号套给全部记录；祖先链无声明才回落事件级首见值（模型名层级
        有版本漂移、可能不在 usage 祖先链上），再无则哨兵。
        """
        if isinstance(o, dict):
            m = _direct_model(o) or model
            if isinstance(o.get("inputTokens"), (int, float)) or isinstance(o.get("outputTokens"), (int, float)):
                try:
                    inp = int(o.get("inputTokens", 0) or 0)
                    otp = int(o.get("outputTokens", 0) or 0)
                    tot = int(o.get("totalTokens", 0) or 0) or (inp + otp)
                    found.append({"input": inp, "output": otp,
                                  "cache_read": int(o.get("cacheReadTokens", 0) or 0),
                                  "total": tot, "model": m})
                except (TypeError, ValueError):
                    pass
                return
            for v in o.values():
                _walk(v, m, found)
        elif isinstance(o, list):
            for v in o:
                _walk(v, model, found)

    turn = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            evt = json.loads(line)
        except Exception:
            continue  # v4 行漂移：fail-open 跳行
        found: List[Dict[str, Any]] = []
        _walk(evt, _model_of(evt) or model_unknown(), found)
        seen: set = set()
        for u in found:
            key = (u["input"], u["output"], u["cache_read"], u["total"])
            if key in seen:
                continue
            seen.add(key)
            turn += 1
            out.append(dict(u, turn=turn))
    return out


_TOKEN_FIELDS = ("input", "output", "cache_read", "cache_write", "reasoning")


def parse_atomcode_session_usage(cwd: str, sessions_root: str = "") -> List[Dict[str, Any]]:
    """atomcode 会话账本解析（Issue #6456）：`~/.atomcode/sessions/*/<sid>.events`。

    headless 的 `usage` 事件只带 token（直报路径因此恒缺模型名），模型名在同
    (turn, round) 的 `request_header` 里——两条事件按 (turn, round) 连接补齐。
    会话文件按账本 `header.cwd` 认领：多个会话共存时只取 cwd 匹配本任务的文件，
    认领不到（老版本 CLI 不落会话文件）返回 []，调用方退回直报。

    token 拆分与 atomcode 模块 `split_usage` 同口径：input = prompt - cached、
    output = completion、cache_read = cached（prompt 含缓存命中，不可与 cached 相加）。
    记录带内部键 `_session_file`（resume 水位按文件截断用），调用侧用前剥离。
    幂等键成分：每条记录带 `_source_suffix`（会话文件名，1 起的 `turn` 为**该
    文件内**序号）——台账 dedup 键由 (source, model, turn) 派生，若 turn 取跨文件
    全局排名，resume 新建会话文件排序在旧文件之前时会占用旧记录已落库的 turn，
    UPSERT 覆盖丢 token；文件名入 source、序号按文件内记，新文件出现在任何
    排序位置都不改旧记录的键。

    fail-open：目录不存在、行 JSON 漂移——跳过/返回 []，不炸采集链。
    """
    if not cwd:
        return []
    root = sessions_root or os.path.join(os.path.expanduser("~"), ".atomcode", "sessions")
    if not os.path.isdir(root):
        return []
    want = os.path.realpath(cwd)
    out: List[Dict[str, Any]] = []

    for entry in sorted(os.listdir(root)):
        sub = os.path.join(root, entry)
        if not os.path.isdir(sub):
            continue
        for fname in sorted(os.listdir(sub)):
            if not fname.endswith(".events"):
                continue
            out.extend(_atomcode_file_records(os.path.join(sub, fname), fname, want))
    return out


def _atomcode_file_records(path: str, fname: str, want: str) -> List[Dict[str, Any]]:
    """单个 atomcode 会话文件 -> 用量记录；cwd 不匹配本任务时返回 []。

    会话认领在首行 header（IO 口径）：先 readline 判定——未认领的无关会话
    只花一次 readline，不整读（长驻 worker 的会话树里与本任务无关的文件是
    多数，start()/finish() 各走一遍）。首行不是可判定 header（老形态/漂移）
    时 fail-open 整读扫描，认领行为与全量路径一致。
    行内两遍职责：先按 (turn, round) 收集 request_header 的模型名并认领 cwd，
    再对 usage 事件拆 token 并连接模型名。
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            first = fh.readline().strip()
    except OSError:
        return []
    if first:
        try:
            evt = json.loads(first)
        except Exception:
            evt = None
        if isinstance(evt, dict) and (evt.get("type") or "") == "request_header":
            # 首行 header 不带 cwd 时不可判定（不是不认领）：后续行的 header
            # 仍可认领本任务会话，直接丢弃会静默漏计该会话的 token 与模型名。
            cwds = _claim_cwds(evt)
            if cwds and not any(os.path.realpath(c) == want for c in cwds):
                return []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    models: Dict[tuple, str] = {}
    claimed = False
    usage_evts: List[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            evt = json.loads(line)
        except Exception as e:
            # 行漂移：fail-open 跳行，留痕便于发现账本被截断/混入脏数据
            log.debug("usage_collect: skip malformed atomcode ledger line in %s: %r",
                      fname, e)
            continue
        if not isinstance(evt, dict):
            continue
        kind = evt.get("type") or ""
        key = (evt.get("turn"), evt.get("round"))
        if kind == "request_header":
            m = _evt_model_of(evt)
            if m:
                models[key] = m
            if not claimed and any(os.path.realpath(c) == want for c in _claim_cwds(evt)):
                claimed = True
        elif kind == "usage":
            usage_evts.append(evt)
    if not claimed:
        return []
    from src.domains.runtime.engine.atomcode import split_usage as _ac_split
    out: List[Dict[str, Any]] = []
    file_ordinal = 0
    for evt in usage_evts:
        try:
            rec = _ac_split(evt)
        except Exception as e:
            log.debug("usage_collect: atomcode usage event split failed in %s: %r",
                      fname, e)
            continue
        if not (rec["input"] or rec["output"] or rec["cache_read"]):
            continue
        key = (evt.get("turn"), evt.get("round"))
        rec["model"] = models.get(key) or model_unknown()
        rec["_session_file"] = path
        # 幂等键成分按「会话文件标识 + 文件内序号」派生（见主函数 docstring）：
        # 文件名入 source 后缀、turn 从 1 起在**本文件内**编号，跨文件不共享。
        rec["_source_suffix"] = fname
        file_ordinal += 1
        rec["turn"] = file_ordinal
        out.append(rec)
    return out


def _claim_cwds(evt: dict) -> List[str]:
    """事件 header.cwd 与顶层 cwd 上的候选工作目录（认领用）。"""
    header = evt.get("header") if isinstance(evt.get("header"), dict) else {}
    raw = [str(header.get("cwd") or ""), str(evt.get("cwd") or "")]
    return [r for r in raw if r]


def _evt_model_of(evt: dict) -> str:
    """事件或其 header 上的首个模型标识（modelID/modelId/model）。"""
    for holder in (evt, evt.get("header") if isinstance(evt.get("header"), dict) else {}):
        for k in ("modelID", "modelId", "model"):
            v = holder.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""

#: 云沙箱但沙箱 home 尚未解析出来时的占位 home —— **绝不回落到主机 `~`**：
#: 主机上的引擎账本（`~/.hermes/state.db` 等）属于别的运行，读进来会冒充本次用量。
_CLOUD_HOME_UNKNOWN = "/__unknown_sandbox_home__"


#: 与 insight ``MODEL_UNKNOWN`` 同值的回落字面量——worker 最小 venv 没有 insight 域的
#: 依赖链（prometheus_client 等），门面 import 失败时哨兵仍须有值，采集不因哨兵取值中断。
_MODEL_UNKNOWN_FALLBACK = "unknown"


def model_unknown() -> str:
    """模型名缺失/无效的哨兵值（Issue #6456），单源取自 insight 域公共门面——
    runtime 不跨域直读 insight 内部模块；门面不可 import 时回落同值字面量。
    agent/cloud_worker 的上报载荷也经本函数取哨兵，不 import 私有名。"""
    try:
        from src.domains.insight.public import model_unknown as _impl
        return _impl()
    except Exception:
        return _MODEL_UNKNOWN_FALLBACK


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
    EXPORT_DSH_SESSION = "dsh-session.v4.jsonl.zstd"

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

    def _strategy(self) -> Dict[str, str]:
        """本引擎的账本策略（mode → 方法名表）；event_stream/none 不占表位。"""
        return _MODE_STRATEGIES.get(self._usage_mode()) or {}

    def start(self) -> None:
        self._started = True
        try:
            # [B5] 账本分派模式来自 descriptor（alias 归一：aishell→hwcloud）。
            # 三阶段（基线/抽取/导出）查 _MODE_STRATEGIES 分派，mode 行为单点注册。
            st = self._strategy()
            if st:
                self._baseline = getattr(self, st["baseline"])()
            # event_stream: 每轮增量由 feed 喂入,无需基线。
            # none: 无 token 账本——不落基线、不误入 hwcloud/aishell 别名分支。
        except Exception as e:
            log.warning(f"usage_collect: baseline failed engine={self.engine}: {e}")
            self._baseline = {}

    # ---- 各 mode 基线（水位/快照；start 查表调用）----

    def _baseline_hermes(self) -> dict:
        # 键语义随基线 #3904/M1 对齐：hermes 落路径快照，回退后 finish 仍对同一本账
        return {"hermes_by_path": self._hermes_snapshot()}

    def _baseline_hwcloud(self) -> dict:
        return {"hwcloud": self._hwcloud_offset()}

    def _baseline_opencode(self) -> dict:
        return {"opencode": self._opencode_watermark()}

    def _baseline_aishell_dsh(self) -> dict:
        return {"aishell_dsh_records": _aishell_records_so_far(self.cwd, self.session_id)}

    def _baseline_dsh(self) -> dict:
        # dsh 会话账本轨：与 aishell 同源同格式、根在 ~/.dsh/sessions——
        # 水位机制与 aishell 轨一致（resume 同 sid 时只取水位之后部分）。
        return {"dsh_records": _aishell_records_so_far(self.cwd, self.session_id,
                                                      self._dsh_sessions_root())}

    def _baseline_atomcode(self) -> dict:
        # resume 可能换新会话文件（新 sid）也可能续写旧文件——水位按文件记，
        # finish 逐文件截断新增部分。
        return {"atomcode_by_file": self._atomcode_usage_watermark()}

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
        """账本优先 / 直报兜底（PR !2367 E2E 裁定 2026-11-27）。

        适用的分派模式（随基线轨扩展）：本机 hermes_cumulative、云沙箱导出
        账本形态（aishell/dsh 会话账本）、atomcode 会话账本（直报不含模型名，
        账本有 request_header 连接出的模型——账本口径信息更全）。

        反转 _prefer_fed 的取数方向。理由：
        - 本机 state.db 同机可达，de facto 一直是账本口径（直报链路自 hermes v0.19
          camelCase 键名失配起从未成功过，长期被账本短路掩盖）——反转是把既成事实固化
          成 spec，本机口径零漂移（含辅助调用分行）；
        - 云沙箱 state.db 设计上不导出（WAL 快照不一致），直报是唯一通道；
          PromptResponse 直报不含辅助调用（title_generation 等），账本可读时账本更全。
        互斥语义与 _prefer_fed 相同：两条观察路径只取一条，防双计。
        """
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
            st = self._strategy()
            if not st:
                # none: 无账本——不误入 hwcloud/aishell 别名分支（防归因混账）。
                return []
            return getattr(self, st["extract"])()
        except Exception as e:
            log.warning(f"usage_collect: finish failed engine={self.engine}: {e}")
            return self._fed_records()
        finally:
            self._cleanup()

    # ---- 各 mode 抽取（finish 查表调用）----

    def _extract_opencode(self) -> List[Dict[str, Any]]:
        return self._prefer_fed(self._opencode_usage())

    def _extract_hermes(self) -> List[Dict[str, Any]]:
        # PR !2367 E2E 裁定：账本优先、直报兜底（_prefer_ledger），三级取数
        # ①state.db diff → ②snake 直报 → ③camel 直报（别名经 _TOKEN_FIELDS 补齐）
        return self._prefer_ledger(self._hermes_usage())

    def _extract_hwcloud(self) -> List[Dict[str, Any]]:
        return self._prefer_fed(self._hwcloud_usage())

    def _extract_aishell_dsh(self) -> List[Dict[str, Any]]:
        # 二期解析轨：session.v4.jsonl.zstd 解析（zstd 三级依赖 + fail-open）。
        # 云沙箱：账本已导出到本机镜像 → 直接按镜像文件解析；resume 场景按
        # start() 水位截取增量（M1）。账本优先（与 dsh_session 同口径）：
        # 模型名只在账本（assistant/message.data.message.source.model），
        # 直报只有 token——取直报会重新引入缺模型名口径。
        recs = parse_aishell_session_usage(
            self.cwd, self.session_id,
            session_file=self._exported.get(self.EXPORT_AISHELL_SESSION, ""))
        _skip = int((self._baseline or {}).get("aishell_dsh_records") or 0)
        if _skip > 0:
            recs = recs[_skip:]
        return self._prefer_ledger(recs)

    def _extract_dsh(self) -> List[Dict[str, Any]]:
        # dsh 账本优先（事件流只有 usage 不带模型名，模型名在账本
        # assistant/message.data.message.source.model）——直报作兜底
        # （账本不落的老版本 CLI 走原 event_stream 语义）。水位截取与
        # aishell 轨一致。
        recs = parse_aishell_session_usage(
            self.cwd, self.session_id, sessions_root=self._dsh_sessions_root(),
            session_file=self._exported.get(self.EXPORT_DSH_SESSION, ""))
        _skip = int((self._baseline or {}).get("dsh_records") or 0)
        if _skip > 0:
            recs = recs[_skip:]
        return self._prefer_ledger(recs)

    def _extract_atomcode(self) -> List[Dict[str, Any]]:
        # 账本优先、直报兜底——账本有 request_header 连接出的模型名，直报只有
        # token；老版本 CLI 不落会话文件时账本为空，退回直报（原 event_stream
        # 行为）。
        recs = parse_atomcode_session_usage(self.cwd, sessions_root=self._atomcode_sessions_root())
        _base_raw = (self._baseline or {}).get("atomcode_by_file")
        if _base_raw is None and "atomcode_by_file" in (self._baseline or {}):
            # start() 基线解析失败（已 log.warning）：不截断会把历史会话
            # 用量全部当新增（重复计费），放弃账本改走直报兜底
            log.warning("usage_collect: atomcode baseline unknown, skip ledger "
                        f"engine={self.engine}")
            return self._prefer_ledger([])
        base = _base_raw or {}
        if base:
            seen: Dict[str, int] = {}
            kept: List[Dict[str, Any]] = []
            for r in recs:
                f = str(r.get("_session_file") or "")
                seen[f] = seen.get(f, 0) + 1
                if seen[f] > int(base.get(f) or 0):
                    kept.append(r)
            recs = kept
        for r in recs:
            r.pop("_session_file", None)
        return self._prefer_ledger(recs)


    def ledger_export_specs(self) -> List[Dict[str, str]]:
        specs: List[Dict[str, str]] = []
        try:
            st = self._strategy()
            export = st.get("export")
            if export:
                specs.extend(getattr(self, export)())
        except Exception as e:
            log.warning(f"usage_collect: ledger export specs failed engine={self.engine}: {e}")
        return specs

    # ---- 各 mode 云沙箱导出（杀箱前账本清单；ledger_export_specs 查表调用）----

    def _export_specs_hwcloud(self) -> List[Dict[str, str]]:
        return [{
            "mode": self._usage_mode(),
            "remote_path": self._hwcloud_log_remote(),
            "local_name": self.EXPORT_HWCLOUD_LOG,
        }]

    def _export_specs_aishell_session(self) -> List[Dict[str, str]]:
        if not self.session_id:
            return []
        return [{
            "mode": self._usage_mode(),
            "remote_path": _aishell_session_path(self.cwd, self.session_id, home=self._home()),
            "local_name": self.EXPORT_AISHELL_SESSION,
        }]

    def _export_specs_dsh_session(self) -> List[Dict[str, str]]:
        if not self.session_id:
            return []
        return [{
            "mode": self._usage_mode(),
            "remote_path": _aishell_session_path(self.cwd, self.session_id,
                                                 sessions_root=self._dsh_sessions_root()),
            "local_name": self.EXPORT_DSH_SESSION,
        }]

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

    def _dsh_sessions_root(self) -> str:
        """dsh 会话账本根（`~/.dsh/sessions`；沙箱上下文用沙箱内 home）。"""
        return os.path.join(self._home(), ".dsh", "sessions")

    def _atomcode_sessions_root(self) -> str:
        """atomcode 会话账本根（`~/.atomcode/sessions`；沙箱上下文用沙箱内 home）。"""
        return os.path.join(self._home(), ".atomcode", "sessions")

    def _atomcode_usage_watermark(self) -> Optional[Dict[str, int]]:
        """基线 = 每个被认领会话文件当前已存在的 usage 记录条数（新文件=0）。

        解析失败返回 None（区别于「确实没有历史记录」的空 dict）——调用方
        未知基线时必须放弃账本截断，否则会把该 cwd 下全部历史会话用量当
        本次新增上报（resume/重试场景重复计费）。
        """
        try:
            recs = parse_atomcode_session_usage(self.cwd, sessions_root=self._atomcode_sessions_root())
        except Exception as e:
            log.warning(f"usage_collect: atomcode watermark baseline failed engine={self.engine}: {e}")
            return None
        out: Dict[str, int] = {}
        for r in recs:
            f = str(r.get("_session_file") or "")
            out[f] = out.get(f, 0) + 1
        return out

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
                # model 缺失回落链两侧都收：dict(id/modelID) / 裸串 / 顶层 modelID，
                # 全缺才归一哨兵（与 aishell/hwcloud 同一口径，Issue #6456）。
                model_info = obj.get("model")
                if isinstance(model_info, dict):
                    model = str(model_info.get("id") or model_info.get("modelID") or "").strip()
                    provider = str(model_info.get("providerID") or model_info.get("provider")
                                   or obj.get("providerID") or "")
                elif isinstance(model_info, str):
                    model = model_info.strip()
                    provider = str(obj.get("providerID") or "")
                else:
                    model = str(obj.get("modelID") or "").strip()
                    provider = str(obj.get("providerID") or "")
                key = model or model_unknown()
                a = agg.setdefault(key, {
                    "model": key, "provider": provider,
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

    def _hwcloud_log_candidates(self) -> list:
        """日志候选路径（按优先级）：导出镜像 → 隔离 home → 默认配置链。

        hwcloud CLI 只有在拿到 `OPENAGENT_CLI_CONFIG`（有 provider 配置才会重定位）时
        才写 `<iso>/logs/hwcloud.log`；没有 provider 配置时走自己的默认链写
        `~/.hwcloud/logs/hwcloud.log`。只认隔离目录会把后一种情况整条漏掉。
        """
        cands = []
        exported = self._exported.get(self.EXPORT_HWCLOUD_LOG)
        if exported:
            cands.append(("exported", exported))
        cands.append(("iso", self._hwcloud_log_remote()))
        cands.append(("host", os.path.join(_home_dir(self._home()),
                                          ".hwcloud", "logs", "hwcloud.log")))
        seen, out = set(), []
        for name, path in cands:
            if path and path not in seen:
                seen.add(path)
                out.append((name, path))
        return out

    def _hwcloud_offset(self) -> dict:
        """基线 = 每条候选路径的当前字节数（append-only，只看本次新增）。"""
        out = {}
        for name, path in self._hwcloud_log_candidates():
            try:
                out[name] = os.path.getsize(path)
            except OSError:
                out[name] = 0
        return out

    def _hwcloud_usage(self) -> List[Dict[str, Any]]:
        raw = (self._baseline or {}).get("hwcloud")
        if isinstance(raw, dict):
            base = raw
        elif raw is None:
            base = {}
        else:
            # 旧基线是单个 int（只覆盖隔离目录）→ 归一到 iso 键
            base = {"iso": int(raw or 0)}
        agg: Dict[str, Dict[str, Any]] = {}

        def _take(path: str, offset: int, shared: bool) -> None:
            if not path or not os.path.exists(path):
                return
            # 日志被轮转/重建(当前长度 < 基线)→ 隔离日志退化为整文件解析,避免漏采；
            # 共享日志整文件回读会把别的运行的历史行计入本次任务,基线失效宁可不读。
            if os.path.getsize(path) < offset:
                if shared:
                    return
                offset = 0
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
                    _lc = str(o.get("cwd") or "")
                    if shared:
                        # 共享日志混入别的任务：行必须带 cwd 且与本任务一致才能归属；
                        # 老版本行没有该键，无法归属——宁可漏计也不冒充本次用量。
                        if not _lc or not self.cwd or _lc != self.cwd:
                            continue
                    elif _lc and self.cwd and _lc != self.cwd:
                        continue
                    _ls = str(o.get("session_id") or o.get("session") or "")
                    if _ls and self.session_id and _ls != self.session_id:
                        continue
                    model = str(o.get("model") or "")
                    # 缺模型的行归一哨兵（Issue #6456），与 aishell/opencode 同一口径。
                    key = model or model_unknown()
                    a = agg.setdefault(key, {"model": key, "provider": "",
                                               "input": 0, "output": 0, "turn": 0})
                    a["input"] += int(o.get("prompt_tokens") or 0)
                    a["output"] += int(o.get("completion_tokens") or 0)
                    a["turn"] += 1

        try:
            for name, path in self._hwcloud_log_candidates():
                shared = name == "host"
                off = base.get(name)
                if off is None:
                    if shared:
                        # host 候选是所有任务共享的主机日志：没有 start() 记下的基线
                        # 就没有可信起点，整文件回读会把历史行计入本次任务——不读。
                        continue
                    off = 0
                _take(path, int(off), shared)
        except Exception as e:
            log.warning(f"usage_collect: hwcloud log read failed: {e}")
            return []
        return [v for v in agg.values() if v.get("input") or v.get("output")]


# ---- 账本模式策略表：每 mode 的基线/抽取/导出单点注册 ----
# start()/finish()/ledger_export_specs() 查表分派（getattr 到方法名），
# 不再逐 mode 展开 if/elif——新增 mode 只在本表登记一行，漏登记由
# test_usage_dispatch 的键集对账锁住（表键 ∪ {none, event_stream} 必须等于
# descriptor._USAGE_MODES）。event_stream 每轮增量由 feed 直报、none 无
# token 账本，均不占表位。atomcode_session 无云导出（会话文件在杀箱前由
# worker 直读，无需镜像）。
_MODE_STRATEGIES: Dict[str, Dict[str, str]] = {
    "hermes_cumulative": {"baseline": "_baseline_hermes", "extract": "_extract_hermes"},
    "hwcloud_offset": {"baseline": "_baseline_hwcloud", "extract": "_extract_hwcloud",
                       "export": "_export_specs_hwcloud"},
    "opencode_watermark": {"baseline": "_baseline_opencode", "extract": "_extract_opencode"},
    "aishell_dsh_watermark": {"baseline": "_baseline_aishell_dsh", "extract": "_extract_aishell_dsh",
                              "export": "_export_specs_aishell_session"},
    "dsh_session": {"baseline": "_baseline_dsh", "extract": "_extract_dsh",
                    "export": "_export_specs_dsh_session"},
    "atomcode_session": {"baseline": "_baseline_atomcode", "extract": "_extract_atomcode"},
}


def collect_usage(engine: str, cwd: str = "", session_id: str = "",
                  opencode_db: str = "") -> List[Dict[str, Any]]:
    uc = UsageCollector(engine, cwd=cwd, session_id=session_id, opencode_db=opencode_db)
    uc._started = True
    return uc.finish()