from __future__ import annotations

import atexit
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import weakref
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)


_SNAPSHOT_DIR_RE = re.compile(r"^grape-usage-(\d+)-")
_SNAPSHOT_NO_PROC_MIN_AGE = 7200.0
_PROC_ROOT = "/proc"
_POSIX = os.name == "posix"


def _cleanup_snapshot_at_exit(ref) -> None:
    obj = ref()
    if obj is not None:
        obj._cleanup()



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
    except Exception:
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
        log.info(f"usage_collect: state.db vanished before copy {path}: {e}")
        return None
    except Exception as e:
        log.warning(f"usage_collect: copy/open sqlite failed {path}: {e}")
        return None


def _aishell_sessions_dir_key(cwd: str) -> str:
    return "--" + re.sub(r"[:/\\]+", "-", cwd.strip("/\\")).strip("-") + "--"


def _aishell_records_so_far(cwd: str, session_id: str, sessions_root: str = "") -> int:
    try:
        return len(parse_aishell_session_usage(cwd, session_id, sessions_root=sessions_root))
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
    dir_key = _aishell_sessions_dir_key(cwd)
    path = session_file or _os.path.join(home, dir_key, session_id, "session.v4.jsonl.zstd")
    if not _os.path.isfile(path):
        return []
    data = None
    try:
        import zstandard
        with open(path, "rb") as fh:
            data = zstandard.ZstdDecompressor().stream_reader(fh).read()
    except ImportError:
        pass
    except Exception as e:
        log.warning(f"usage_collect: zstandard read failed ({path}): {e}")
        return []
    if data is None:
        import subprocess as _sp
        try:
            zcli = _sp.run(["zstd", "-dc", path], capture_output=True, timeout=30)
        except (FileNotFoundError, _sp.SubprocessError) as _cli_e:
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
        if not isinstance(o, dict):
            return ""
        for k in ("modelID", "modelId", "model"):
            v = o.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    def _model_of(o) -> str:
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
            continue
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
        rec["_source_suffix"] = fname
        file_ordinal += 1
        rec["turn"] = file_ordinal
        out.append(rec)
    return out


def _claim_cwds(evt: dict) -> List[str]:
    header = evt.get("header") if isinstance(evt.get("header"), dict) else {}
    raw = [str(header.get("cwd") or ""), str(evt.get("cwd") or "")]
    return [r for r in raw if r]


def _evt_model_of(evt: dict) -> str:
    for holder in (evt, evt.get("header") if isinstance(evt.get("header"), dict) else {}):
        for k in ("modelID", "modelId", "model"):
            v = holder.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""

_CLOUD_HOME_UNKNOWN = "/__unknown_sandbox_home__"


_MODEL_UNKNOWN_FALLBACK = "unknown"


def model_unknown() -> str:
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
        self._atexit_ref = None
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
        return _MODE_STRATEGIES.get(self._usage_mode()) or {}

    def start(self) -> None:
        self._started = True
        try:
            st = self._strategy()
            if st:
                self._baseline = getattr(self, st["baseline"])()
        except Exception as e:
            log.warning(f"usage_collect: baseline failed engine={self.engine}: {e}")
            self._baseline = {}


    def _baseline_hermes(self) -> dict:
        return {"hermes_by_path": self._hermes_snapshot()}

    def _baseline_hwcloud(self) -> dict:
        return {"hwcloud": self._hwcloud_offset()}

    def _baseline_opencode(self) -> dict:
        return {"opencode": self._opencode_watermark()}

    def _baseline_aishell_dsh(self) -> dict:
        return {"aishell_dsh_records": _aishell_records_so_far(self.cwd, self.session_id)}

    def _baseline_dsh(self) -> dict:
        return {"dsh_records": _aishell_records_so_far(self.cwd, self.session_id,
                                                      self._dsh_sessions_root())}

    def _baseline_atomcode(self) -> dict:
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
                return []
            return getattr(self, st["extract"])()
        except Exception as e:
            log.warning(f"usage_collect: finish failed engine={self.engine}: {e}")
            return self._fed_records()
        finally:
            self._cleanup()


    def _extract_opencode(self) -> List[Dict[str, Any]]:
        return self._prefer_fed(self._opencode_usage())

    def _extract_hermes(self) -> List[Dict[str, Any]]:
        return self._prefer_ledger(self._hermes_usage())

    def _extract_hwcloud(self) -> List[Dict[str, Any]]:
        return self._prefer_fed(self._hwcloud_usage())

    def _extract_aishell_dsh(self) -> List[Dict[str, Any]]:
        recs = parse_aishell_session_usage(
            self.cwd, self.session_id,
            session_file=self._exported.get(self.EXPORT_AISHELL_SESSION, ""))
        _skip = int((self._baseline or {}).get("aishell_dsh_records") or 0)
        if _skip > 0:
            recs = recs[_skip:]
        return self._prefer_ledger(recs)

    def _extract_dsh(self) -> List[Dict[str, Any]]:
        recs = parse_aishell_session_usage(
            self.cwd, self.session_id, sessions_root=self._dsh_sessions_root(),
            session_file=self._exported.get(self.EXPORT_DSH_SESSION, ""))
        _skip = int((self._baseline or {}).get("dsh_records") or 0)
        if _skip > 0:
            recs = recs[_skip:]
        return self._prefer_ledger(recs)

    def _extract_atomcode(self) -> List[Dict[str, Any]]:
        recs = parse_atomcode_session_usage(self.cwd, sessions_root=self._atomcode_sessions_root())
        _base_raw = (self._baseline or {}).get("atomcode_by_file")
        if _base_raw is None and "atomcode_by_file" in (self._baseline or {}):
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
        _ref = getattr(self, "_atexit_ref", None)
        if _ref is not None:
            self._atexit_ref = None
            try:
                atexit.unregister(_cleanup_snapshot_at_exit, _ref)
            except Exception:
                pass
        _tmpdir = getattr(self, "_tmpdir", None)
        self._tmpdir = None
        if _tmpdir and os.path.isdir(_tmpdir):
            shutil.rmtree(_tmpdir, ignore_errors=True)

    def abort(self) -> None:
        self._cleanup()

    def __del__(self):
        try:
            if getattr(self, "_tmpdir", None):
                self._cleanup()
        except Exception:
            pass

    def _workdir(self) -> str:
        if not self._tmpdir or not os.path.isdir(self._tmpdir):
            self._cleanup()
            self._tmpdir = tempfile.mkdtemp(prefix=f"grape-usage-{os.getpid()}-")
            _ref = weakref.ref(self)
            self._atexit_ref = _ref
            atexit.register(_cleanup_snapshot_at_exit, _ref)
        return self._tmpdir


    @staticmethod
    def _opencode_message_tables(conn: sqlite3.Connection) -> List[str]:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name IN ('session_message', 'message')").fetchall()
        present = {r[0] for r in rows}
        return [t for t in ("session_message", "message") if t in present]

    def _dsh_sessions_root(self) -> str:
        return os.path.join(self._home(), ".dsh", "sessions")

    def _atomcode_sessions_root(self) -> str:
        return os.path.join(self._home(), ".atomcode", "sessions")

    def _atomcode_usage_watermark(self) -> Optional[Dict[str, int]]:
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
            log.error(f"usage_collect: opencode watermark unavailable: {e}")
            return -1
        finally:
            conn.close()

    def _opencode_usage(self) -> List[Dict[str, Any]]:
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
                "_source_suffix": task,
            })
        return recs


    def _hwcloud_log_remote(self) -> str:
        return os.path.join(_fmt_home(_hwcloud_iso_home, self.cwd, self._ledger_home_kw()),
                            "logs", "hwcloud.log")

    def _hwcloud_log_candidates(self) -> list:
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
            base = {"iso": int(raw or 0)}
        agg: Dict[str, Dict[str, Any]] = {}

        def _take(path: str, offset: int, shared: bool) -> None:
            if not path or not os.path.exists(path):
                return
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
                        if not _lc or not self.cwd or _lc != self.cwd:
                            continue
                    elif _lc and self.cwd and _lc != self.cwd:
                        continue
                    _ls = str(o.get("session_id") or o.get("session") or "")
                    if _ls and self.session_id and _ls != self.session_id:
                        continue
                    model = str(o.get("model") or "")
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
                        continue
                    off = 0
                _take(path, int(off), shared)
        except Exception as e:
            log.warning(f"usage_collect: hwcloud log read failed: {e}")
            return []
        return [v for v in agg.values() if v.get("input") or v.get("output")]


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


def _snapshot_owner_dead(pid: int) -> bool:
    if not _POSIX:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError as e:
        return e.errno == errno.ESRCH
    except Exception:
        return False
    return False


def _proc_available() -> bool:
    return os.path.isdir(_PROC_ROOT)


def _path_is_snapshot_ref(dir_path: str, ref: str) -> bool:
    if not ref:
        return False
    ref = ref.removesuffix(" (deleted)")
    if not os.path.isabs(ref):
        return False
    try:
        base = os.path.normpath(os.path.realpath(dir_path))
        candidate = os.path.normpath(os.path.realpath(ref))
    except OSError:
        return True
    return candidate == base or candidate.startswith(base + os.sep)


def _proc_references_snapshot(pid: int, path: str) -> bool:
    base = os.path.join(_PROC_ROOT, str(pid))
    if not os.path.isdir(base):
        return False
    try:
        cwd_ref = os.readlink(os.path.join(base, "cwd"))
    except FileNotFoundError:
        cwd_ref = ""
    except OSError:
        return True
    if _path_is_snapshot_ref(path, cwd_ref):
        return True
    fd_dir = os.path.join(base, "fd")
    try:
        names = os.listdir(fd_dir)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    for name in names:
        try:
            ref = os.readlink(os.path.join(fd_dir, name))
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if _path_is_snapshot_ref(path, ref):
            return True
    return False


def sweep_dead_snapshots(root: str = "") -> int:
    removed = 0
    try:
        base = root or tempfile.gettempdir()
        try:
            names = os.listdir(base)
        except OSError as e:
            log.warning(f"usage_collect: sweep skipped, cannot list {base}: {e}")
            return 0
        own_pid = os.getpid()
        proc_available = _proc_available()
        for name in names:
            m = _SNAPSHOT_DIR_RE.match(name)
            if not m:
                continue
            pid = int(m.group(1))
            if pid <= 0 or pid == own_pid:
                continue
            path = os.path.join(base, name)
            try:
                if not os.path.isdir(path) or os.path.islink(path):
                    continue
                if not _snapshot_owner_dead(pid):
                    continue
                if proc_available:
                    if _proc_references_snapshot(pid, path):
                        continue
                else:
                    try:
                        age = time.time() - os.path.getmtime(path)
                    except OSError:
                        continue
                    if age < _SNAPSHOT_NO_PROC_MIN_AGE:
                        continue
                shutil.rmtree(path, ignore_errors=True)
                if os.path.lexists(path):
                    log.warning(f"usage_collect: sweep failed, snapshot still present: {path}")
                    continue
                removed += 1
                log.info(f"usage_collect: swept dead snapshot {path}")
            except Exception as e:
                log.warning(f"usage_collect: sweep failed path={path}: {e}")
    except Exception as e:
        log.warning(f"usage_collect: sweep failed: {e}")
    return removed
