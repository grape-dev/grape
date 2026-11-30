"""引擎侧 LLM 用量账本采集(worker 侧)。

设计文档:docs/weekly-07/observability-llm-usage-design.md §3.1

**为什么不是"解析 ACP 事件流"**:实测两个 ACP 引擎的 `usage_update` 都不带计费 token——
hermes 只给 {size, used}(上下文压力),hwcloud 给 {cost, used, size}(有成本、无 input/output 拆分)。
所以只能读各引擎自己的账本:

| 引擎 | 账本 | 语义 | 归属键 |
|---|---|---|---|
| codex | 事件流 `turn.completed.usage` | 每轮**增量** | 进程内 |
| opencode | SQLite `message.data.tokens` | 每消息**增量** | session_id |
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


# ---------------------------------------------------------------- 路径解析

def _cwd_hash(cwd: str) -> str:
    """与 src/domains/runtime/agents/{hermes,hwcloud}_acp.py 的隔离目录算法保持一致。"""
    return hashlib.md5((cwd or ".").encode()).hexdigest()[:12]


def _home_dir(home: str = "") -> str:
    """home 解析 —— 云沙箱场景用沙箱内的 home（`CloudSandbox.get_home()`）。

    账本路径都挂在 home 下：worker 主机上的 `~` 与沙箱内的 home 不是同一个目录，
    云路径必须显式传入沙箱 home，否则恒读到「文件不存在」而静默记 0。
    """
    return (home or "").strip() or os.path.expanduser("~")


def _fmt_home(fn, cwd: str, home: str) -> str:
    """调用 home 相关路径函数：无沙箱 home 时保持原单参调用（存量单测 monkeypatch 口径）。"""
    return fn(cwd, home=home) if (home or "").strip() else fn(cwd)


def _hermes_iso_home(cwd: str, home: str = "") -> str:
    root = os.path.join(_home_dir(home), ".cache", "hermes-acp-homes")
    return os.path.join(root, _cwd_hash(cwd))


def _hermes_shared_home_fallback(cwd: str) -> bool:
    """本进程内该 cwd 是否因 overlay 不可用回退到了共享 HERMES_HOME。

    标记由 `agents/hermes_acp.py` 的 `stream_execute` 在真正回退时写入；拿不到
    标记（模块导入失败/未回退）一律按「未回退」处理 —— 宁可少读共享账本，也不能
    把共享库里别的历史累计当成本次用量。
    """
    try:
        from src.domains.runtime.agents.hermes_acp import shared_home_fallback_cwds
        return (cwd or ".") in shared_home_fallback_cwds()
    except Exception:  # noqa: BLE001 - 采集不能因标记缺失而报错
        return False


def _hermes_shared_state_db_path() -> str:
    shared_home = os.path.expanduser(os.environ.get("HERMES_HOME", "~/.hermes"))
    return os.path.join(shared_home, "state.db")


def _hermes_state_db_paths(cwd: str, include_shared: bool = False, home: str = "") -> List[str]:
    """hermes 账本候选路径（overlay 优先，回退过的 cwd 追加共享 HERMES_HOME）。

    Issue #3904：overlay 被可用性自检判不可用时整个目录会被 `_remove_overlay_tree`
    删掉、引擎改用共享 HERMES_HOME —— 账本也随之写在共享 `state.db` 里。只认
    overlay 路径会在回退场景逐任务刷 `copy/open sqlite failed ... No such file`
    并丢失用量。回退事实由 hermes_acp 打标，命中才追加共享候选。

    ``include_shared``：记基线时必须无条件带上共享候选。回退标记由
    `stream_execute` 在 `start()` **之后**才写入，只按标记选路径会让基线漏掉
    共享账本 → finish 读全量、基线为空，把共享库里别的历史累计当成本次用量。
    """
    paths = [os.path.join(_fmt_home(_hermes_iso_home, cwd, home), "state.db")]
    shared = _hermes_shared_state_db_path()
    # 云沙箱（home 已给）：只认沙箱内路径 —— 主机共享 HERMES_HOME 是别的运行的账本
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
    """打开引擎 SQLite 账本(只读)。

    小库(≤ copy_max_mb)拷贝 db + -wal + -shm 三件套到临时目录再读:进程已退出且 WAL 未
    checkpoint 时,直接对现场库开只读连接可能读不到最新数据(设计文档 §3.1「WAL 陷阱」)。
    大库(opencode 生产库实测 750MB+)整库拷贝的代价不可接受 ⇒ 直接只读连接,失败再退化为拷贝。
    """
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


def _sum_tokens(row: Dict[str, Any]) -> int:
    return sum(int(row.get(k) or 0) for k in
               ("input_tokens", "output_tokens", "cache_read_tokens",
                "cache_write_tokens", "reasoning_tokens"))


# ---------------------------------------------------------------- 采集器

def _aishell_sessions_dir_key(cwd: str) -> str:
    """QA #1230 R1：cwd → ~/.aishell/sessions 目录键（'/' ':' '\\' 折叠为 '-'）。

    例：/tmp → --tmp--；C:\\Users\\dev → --C-Users-dev--（引擎侧 ':\\' 折叠为
    单个 '-'，QA 纯字符串复现实证）。纯字符串逻辑，用例锁死该规则。
    """
    return "--" + re.sub(r"[:/\\]+", "-", cwd.strip("/\\")).strip("-") + "--"


def _aishell_records_so_far(cwd: str, session_id: str) -> int:
    """M1 水位：会话文件当前已存在的 usage 记录条数（新文件/解析失败=0）。"""
    try:
        return len(parse_aishell_session_usage(cwd, session_id))
    except Exception:
        return 0


def _aishell_session_path(cwd: str, session_id: str, home: str = "",
                          sessions_root: str = "") -> str:
    """aishell(dsh) 会话账本路径（`~/.aishell/sessions/<cwd-key>/<sid>/session.v4.jsonl.zstd`）。

    云沙箱场景 home 传沙箱内 home（`CloudSandbox.get_home()`）；解析侧也可直接给
    `sessions_root`（导出到主机临时目录后的镜像根）。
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
        return []  # 任务未产生会话文件（未跑模型步）——正常空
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
        """递归提取含 inputTokens 的 usage dict（v4 事件嵌套深，通用提取防漂移）。"""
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
            continue  # v4 行漂移：fail-open 跳行
    return out


_TOKEN_FIELDS = ("input", "output", "cache_read", "cache_write", "reasoning")

#: 云沙箱但沙箱 home 尚未解析出来时的占位 home —— **绝不回落到主机 `~`**：
#: 主机上的引擎账本（`~/.hermes/state.db` 等）属于别的运行，读进来会冒充本次用量。
_CLOUD_HOME_UNKNOWN = "/__unknown_sandbox_home__"


def _has_usage(rec: Dict[str, Any]) -> bool:
    """记录是否有真实用量（全 0 不入账，与台账 0 值纪律一致）。"""
    for key in _TOKEN_FIELDS:
        raw = rec.get(key)
        if raw is None or raw == "":
            continue
        try:
            if int(raw):
                return True
        except (TypeError, ValueError):
            return True     # 形态异常交给下游归一，不在这里吞掉真实记录
    return bool(rec.get("cost_usd"))


class UsageCollector:
    """任务级用量采集器:start() 记基线 → 执行 → finish() 取本次增量。

    codex 无落盘账本,由事件流喂入(`feed`);其余三个引擎读本地账本。

    ``sandbox_home``（issue #4461）：云沙箱任务传沙箱内 home —— 账本（hermes
    state.db / hwcloud 日志 / aishell 会话文件）都在沙箱里，主机 home 不是同一个
    目录。调用方在杀箱前用 `read_file_bytes` 导出账本，经 `accept_exported()`
    落成本机镜像后再由 `finish()` 解析。
    """

    #: 导出到本机镜像的账本名（`ledger_export_specs()` → `accept_exported()` 对齐）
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
        self._fed: List[Dict[str, Any]] = []          # 引擎直报累积（含 codex/atomcode/hermes）
        self._turn = 0
        self._tmpdir: Optional[str] = None
        self._exported: Dict[str, str] = {}           # 账本名 → 本机镜像路径

    # -------------------------------------------------- 生命周期

    def _home(self) -> str:
        """账本根目录：云沙箱用沙箱内 home，否则本机 `~`。

        云沙箱但 home 未解析出来时用占位路径（不回落主机 `~`，防止把主机别的运行的
        账本当成本次用量）；导出清单因此会指向不存在的文件 → 记 info（账本缺失），
        由事件直报兜底。
        """
        if self.sandbox_home:
            return self.sandbox_home
        return _CLOUD_HOME_UNKNOWN if self.cloud else os.path.expanduser("~")

    def _ledger_home_kw(self) -> str:
        """账本路径函数的 home 实参：本机为空串（保持存量单参调用口径），沙箱上下文恒给具体 home。"""
        return self._home() if (self.cloud or self.sandbox_home) else ""

    def _usage_mode(self) -> str:
        """[B5] 账本分派模式来自 descriptor（alias 归一：aishell→hwcloud）。"""
        from src.domains.runtime.engine.descriptor import get_registry
        return get_registry().usage_mode(self.engine)

    def start(self) -> None:
        """任务开始前调用:记累计型账本的基线。失败静默降级。"""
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
                # 二期解析轨（arch 基线已落地）：M1（QA #1230）——resume 复用同一
                # session_id 时全量解析会重复计入历史轮次，start 记水位（会话
                # 文件已存在的记录条数），finish 只解析水位之后部分（对齐 hwcloud
                # 按字节偏移的先例）。新会话文件不存在时水位为 0。
                self._baseline = {"aishell_dsh_records": _aishell_records_so_far(self.cwd, self.session_id)}
            # event_stream: 每轮增量由 feed 喂入,无需基线。
            # none: 无 token 账本——不落基线、不误入 hwcloud/aishell 别名分支。
        except Exception as e:
            log.warning(f"usage_collect: baseline failed engine={self.engine}: {e}")
            self._baseline = {}

    def feed(self, evt_type: str, data: Any) -> Optional[Dict[str, Any]]:
        """流式引擎(codex / atomcode / hermes ACP)在事件循环里喂事件。

        两种入口（issue #727 起统一入 `_fed`）：
        - codex：`step_finish` 事件携带 `usage` 拆分 dict；
        - atomcode / hermes：独立 `("usage", {...})` 事件——每轮用量直报，
          与 hermes 的 PromptResponse 直报同口径。

        **语义隔离**（issue #4461）：只有含 token 字段的 dict 才记账。aishell 的
        `usage_update` 是 `{used,size}` 上下文占用（事件是 "context usage ..."
        字符串），不是计费 token —— 非 dict 一律丢弃，不产生台账行。

        Returns: 本次入账的记录（含单调 `turn`），未入账时 None（供调用方即时上报）。
        """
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
        """直报记录副本（按 turn 去重，同一 turn 最后一次为准；全 0 记录不入账）。"""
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
        """直报优先（#727）/ 账本兜底（#4461）。

        同一笔开销两条观察路径（PromptResponse 直报 / 引擎账本）只能取一条，
        有直报就用直报，否则用账本 —— 混用会双计。
        """
        fed = self._fed_records()
        if fed:
            return self._tier_mark(fed, "fed")
        return self._tier_mark(ledger_recs, "ledger")

    def _prefer_ledger(self, ledger_recs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """账本优先 / 直报兜底（PR !2367 E2E 裁定 2026-11-27，仅 hermes_cumulative 用）。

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
        """任务结束后调用:返回本次任务的用量记录列表(可能为空)。

        session_id:引擎在本次运行中实际使用的会话号(opencode 新会话只有跑完才知道,
        由调用方从 done 事件取 oc_session_id 传入),覆盖构造时的值。

        取值口径（issue #4461）：
        1. 事件流直报（`_fed`）优先 —— #727 口径，直报与账本是同一笔开销的两路观察；
        2. 账本可读（本机 / 或云沙箱已 `accept_exported()` 导出）时用账本；
        3. 账本读不到（云沙箱未导出/文件缺失）且无直报 → 返回空，绝不假装 0 记账。
        """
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
            # none: 无账本——不误入 hwcloud/aishell 别名分支（防归因混账）。
            return []
        except Exception as e:
            log.warning(f"usage_collect: finish failed engine={self.engine}: {e}")
            return self._fed_records()
        finally:
            self._cleanup()

    # -------------------------------------------------- 云沙箱账本导出

    def ledger_export_specs(self) -> List[Dict[str, str]]:
        """需要杀箱前导出的账本清单（issue #4461）。

        账本型引擎（aishell-dsh / hwcloud 日志）在云沙箱里只存在于沙箱文件系统，
        `_sandbox.kill()` 之后不可达 —— 调用方先用 `read_file_bytes` 取回字节，
        再 `accept_exported()` 落到本机镜像，`finish()` 才会解析到真实用量。
        ACP 直报引擎（hermes）由 PromptResponse 事件直报覆盖，不导出 state.db
        （多文件 WAL 形态导出易残缺）；opencode 的库生产实测 750MB+，逐任务整库
        导出不可接受 —— 该引擎云路径的用量缺口（无事件、无导出）单列 follow-up，
        不静默记 0。
        """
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
        except Exception as e:      # 采集不拖垮任务主链路
            log.warning(f"usage_collect: ledger export specs failed engine={self.engine}: {e}")
        return specs

    def accept_exported(self, local_name: str, blob: bytes) -> bool:
        """接收沙箱账本字节 → 写本机镜像（供 `finish()` 解析）。失败返回 False。"""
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
        """销毁临时目录并复位指针（issue #4151）。

        finish() 的 finally 会调用本方法。`_report_llm_usage` 在首次采集为空时会等 1.5s
        再 finish() 一次兜 hermes 账本异步落盘竞态——只 rmtree 不复位的话，二次
        `_workdir()` 会把已删除路径交回去，`shutil.copy2` 抛 ENOENT，采集恒空
        （obs_llm_usage 少计 + 每次重试一条 "copy/open sqlite failed" 告警）。
        销毁与复位同点：任何调用方都不会漏复位。
        """
        if self._tmpdir and os.path.isdir(self._tmpdir):
            shutil.rmtree(self._tmpdir, ignore_errors=True)
        self._tmpdir = None

    def _workdir(self) -> str:
        """取临时目录；指针为空或目录已被外部删除时重建（issue #4151）。

        复位修主因，这里的 `isdir` 校验兜目录被外部清理 / 旧实例残留指针。
        """
        if not self._tmpdir or not os.path.isdir(self._tmpdir):
            self._tmpdir = tempfile.mkdtemp(prefix="grape-usage-")
        return self._tmpdir

    # -------------------------------------------------- opencode

    def _opencode_watermark(self) -> int:
        """基线 = 全库当前最大 time_created(毫秒)。

        不按 session 取:新会话的 session_id 要跑完才知道,start() 时拿不到。
        用全库水位即可精确圈出"本任务新写入的消息"(opencode 的 time_created 单调递增)。
        """
        conn = _open_sqlite_readonly(self.opencode_db, self._workdir())
        if conn is None:
            return 0
        try:
            row = conn.execute("SELECT MAX(time_created) FROM message").fetchone()
            return int(row[0] or 0) if row else 0
        except Exception as e:
            log.warning(f"usage_collect: opencode watermark failed: {e}")
            return 0
        finally:
            conn.close()

    def _opencode_usage(self) -> List[Dict[str, Any]]:
        """按 session 聚合 assistant 消息的 tokens(只取基线之后的新消息)。"""
        if not self.session_id:
            return []
        watermark = int((self._baseline or {}).get("opencode") or 0)
        conn = _open_sqlite_readonly(self.opencode_db, self._workdir())
        if conn is None:
            return []
        try:
            cur = conn.execute(
                "SELECT data, time_created FROM message"
                " WHERE session_id=? AND time_created > ? ORDER BY time_created",
                (self.session_id, watermark))
            agg: Dict[str, Dict[str, Any]] = {}
            for data, _ts in cur.fetchall():
                try:
                    obj = json.loads(data)
                except (TypeError, ValueError):
                    continue
                tk = obj.get("tokens") or {}
                if not tk:
                    continue
                model = str(obj.get("modelID") or "")
                key = model or "unknown"
                a = agg.setdefault(key, {
                    "model": model, "provider": str(obj.get("providerID") or ""),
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

    # -------------------------------------------------- hermes

    def _hermes_db_path(self) -> str:
        """本次采集实际要读的账本路径（overlay 优先，回退命中才用共享）。"""
        # Issue #3904：overlay 优先；回退共享 home 时账本在共享 HERMES_HOME/state.db
        candidates = _hermes_state_db_paths(self.cwd, home=self._ledger_home_kw())
        db_path = next((p for p in candidates if os.path.exists(p)), "")
        if not db_path:
            # 两个位置都没有账本：任务未跑模型步或账本已随 overlay 清理 —— DEBUG 即可
            log.debug(f"usage_collect: hermes state.db not found (tried {candidates})")
        elif db_path != candidates[0]:
            log.info(f"usage_collect: hermes ledger from shared home {db_path} "
                     f"(overlay missing: {candidates[0]})")
        return db_path

    def _hermes_rows_at(self, db_path: str) -> Dict[str, Dict[str, int]]:
        """读指定账本：{key: 计数} —— key = f"{session_id}|{model}|{task}"。"""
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
        """基线：按账本路径分别快照（overlay + 共享候选都可能被 finish 选中）。

        Issue #3904 Required：start() 时回退标记尚未写入，不能只快照 overlay ——
        否则「先 start 基线、后回退」的时序下 finish 读共享全量、基线为空，会把
        共享库里其他任务的历史累计计入本次。按路径分账，finish 用实际读取路径
        对应的那份基线算差值。
        """
        snapshot: Dict[str, Dict[str, Dict[str, int]]] = {}
        for path in _hermes_state_db_paths(self.cwd, include_shared=True, home=self._ledger_home_kw()):
            if os.path.exists(path):
                snapshot[path] = self._hermes_rows_at(path)
        return snapshot

    def _hermes_usage(self) -> List[Dict[str, Any]]:
        """累计值 → 取差值(本任务新增部分)。续接会话时这是唯一正确做法。"""
        db_path = self._hermes_db_path()
        # 新格式按路径分账；兼容手工注入的旧格式 {"hermes": {rowkey: {...}}}。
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

    # -------------------------------------------------- hwcloud / aishell

    def _hwcloud_log_remote(self) -> str:
        """账本导出用的远端日志路径（按沙箱 home 推导，与解析侧同一隔离算法）。"""
        return os.path.join(_fmt_home(_hwcloud_iso_home, self.cwd, self._ledger_home_kw()),
                            "logs", "hwcloud.log")

    def _hwcloud_log(self) -> str:
        """解析用的日志路径：已导出镜像优先（云沙箱），否则本机隔离目录。"""
        exported = self._exported.get(self.EXPORT_HWCLOUD_LOG)
        if exported:
            return exported
        return self._hwcloud_log_remote()

    def _hwcloud_offset(self) -> int:
        """基线 = 日志当前字节数(日志是 append-only,只看本次新增)。"""
        try:
            return os.path.getsize(self._hwcloud_log())
        except OSError:
            return 0

    def _hwcloud_usage(self) -> List[Dict[str, Any]]:
        path = self._hwcloud_log()
        offset = int((self._baseline or {}).get("hwcloud") or 0)
        if not os.path.exists(path):
            return []
        # 日志被轮转/重建(当前长度 < 基线)→ 退化为整文件解析,避免漏采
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
    """一次性采集(无法记基线时的兜底:仅适用于独立会话的引擎)。

    优先用 UsageCollector 的 start/finish 两段式——累计型账本(hermes/hwcloud 日志)
    没有基线会重复计入历史。本函数只做静态读取,不做差值。
    """
    uc = UsageCollector(engine, cwd=cwd, session_id=session_id, opencode_db=opencode_db)
    uc._started = True
    return uc.finish()