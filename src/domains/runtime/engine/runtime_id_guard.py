
import json
import logging
import os
import socket
import time
import urllib.request

log = logging.getLogger("devops-bot")

# 结构化错误码（日志/信号/告警共用同一口径，禁止散落字符串）
RUNTIME_ID_MISSING = "RUNTIME_ID_MISSING"

# 契约外失败（`http_403`/`http_422` 等）的归并桶：不再静默丢弃——计入连败、照样上报，
# 真实 reason 随信号（`raw_reason`）与日志带出，服务端按 other 计数与告警。
OTHER_REASON = "other"

# 探活失败归因口径：未注册(id_missing) / 无权限(unauthorized) / 行已删(not_found) /
# 已注册但无标签(no_tags) / 契约外失败(other)。与服务端 RUNTIME_TAGS_PROBE_REASONS
# 同口径（漂移看护）。
PROBE_REASONS = ("id_missing", "unauthorized", "not_found", "no_tags", OTHER_REASON)

# 网络类失败不进标签探活指标（连通性由心跳指标负责），仅日志可诊断
NETWORK_REASON = "network"

SIGNAL_PATH = "/api/runtime/runtime-tags-probe/signal"

# 上报失败（死地址/无 token）的本地兜底落点：值守可据此发现「上报链路自身不可用」
FALLBACK_FILE = "runtime-tags-probe-alerts.jsonl"

# 连续失败达该次数才首次告警（env 可调；非法值回退默认）
ALERT_AFTER_ENV = "RUNTIME_TAGS_PROBE_ALERT_AFTER"
DEFAULT_ALERT_AFTER = 3


def parse_runtime_id(raw) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, float):
        return int(raw) if raw.is_integer() and raw > 0 else None
    if isinstance(raw, str):
        s = raw.strip()
        if not s or not s.isdigit():
            return None
        if len(s) > 1 and s[0] == "0":
            return None
        val = int(s)
        return val if val > 0 else None
    return None


def is_valid_runtime_id(raw) -> bool:
    return parse_runtime_id(raw) is not None


def _alert_after() -> int:
    raw = (os.environ.get(ALERT_AFTER_ENV) or "").strip()
    try:
        val = int(raw) if raw else DEFAULT_ALERT_AFTER
    except ValueError:
        return DEFAULT_ALERT_AFTER
    return max(1, val)


class RuntimeIdMissingError(Exception):

    code = RUNTIME_ID_MISSING

    def __init__(self, runtime_id_raw, *, host: str = "", context: str = ""):
        self.runtime_id_raw = runtime_id_raw
        self.host = host or socket.gethostname()
        self.context = context
        self.message = (f"runtime_id {runtime_id_raw!r} is not a positive integer; "
                        f"request skipped (context={context or '-'}, host={self.host})")
        super().__init__(self.message)

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "host": self.host,
            "runtime_id": "" if self.runtime_id_raw is None else str(self.runtime_id_raw),
            "context": self.context,
            "message": self.message,
        }


def missing_runtime_id_error(runtime_id_raw, *, host: str = "", context: str = "") -> RuntimeIdMissingError:
    return RuntimeIdMissingError(runtime_id_raw, host=host, context=context)


def tag_probe_signal_sink(base_url: str | None = None, token: str | None = None,
                          config_dir: str | os.PathLike | None = None,
                          timeout: float = 5.0):
    from src.domains.runtime.engine.contract_guard import cache_dir, worker_server_url

    def _sink(signal: dict) -> bool:
        payload = dict(signal)
        payload.setdefault("host", socket.gethostname())
        payload.setdefault("pid", os.getpid())
        payload.setdefault("ts", time.time())
        url = (base_url if base_url is not None else worker_server_url(config_dir)).rstrip("/")
        if token is None:
            tok = (os.environ.get("RUNTIME_TOKEN") or "").strip()
        else:
            tok = token
        ok = False
        if url and tok:
            try:
                req = urllib.request.Request(
                    f"{url}{SIGNAL_PATH}",
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Authorization": f"Bearer {tok}",
                             "Content-Type": "application/json"},
                    method="POST")
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    status = getattr(resp, "status", None)
                    if status is None:
                        status = resp.getcode()
                    ok = status is not None and 200 <= status < 300
            except Exception:
                ok = False
        if not ok:
            try:
                d = cache_dir(config_dir)
                d.mkdir(parents=True, exist_ok=True)
                line = dict(payload)
                line["fallback"] = "alert-sink-unreachable"
                with open(d / FALLBACK_FILE, "a", encoding="utf-8") as f:
                    f.write(json.dumps(line, ensure_ascii=False) + "\n")
            except Exception as e:
                log.debug(f"runtime-id-guard: fallback alert write skipped: {e}")
        return ok

    return _sink


class ProbeFailureReporter:

    def __init__(self, *, threshold: int | None = None, emit_every: int | None = None,
                 sink=None, host: str = "", scene: str = "", rid: int | None = None):
        self.threshold = max(1, int(threshold if threshold is not None else _alert_after()))
        self.emit_every = max(1, int(emit_every if emit_every is not None else self.threshold))
        self.sink = sink if sink is not None else tag_probe_signal_sink()
        self.host = host or socket.gethostname()
        self.scene = scene
        self.rid = rid
        self.consecutive = 0
        self.last_reason = ""
        self.last_raw_reason = ""
        self.emitted = 0
        self._logged_reasons: set[str] = set()

    def _log_reason_once(self, reason: str, why: str):
        if reason in self._logged_reasons or len(self._logged_reasons) >= 64:
            return
        self._logged_reasons.add(reason)
        log.warning(f"runtime tags probe: {why} (rid={self.rid if self.rid is not None else '-'} "
                    f"reason={reason} host={self.host})")

    def observe(self, reason: str) -> bool:
        reason = (reason or "").strip().lower()
        if not reason:
            if self.consecutive:
                log.info(f"runtime tags probe recovered after {self.consecutive} consecutive "
                         f"failure(s) host={self.host} rid={self.rid if self.rid is not None else '-'}"
                         f" last_reason={self.last_reason or '-'}")
            self.consecutive = 0
            self.last_reason = ""
            self.last_raw_reason = ""
            return False
        if reason == NETWORK_REASON:
            # 连通性由心跳指标负责，这里不计连败——但「完全无痕」同样是问题，留一条线索
            self._log_reason_once(reason, "network failure not counted (connectivity is "
                                          "tracked by the heartbeat metric)")
            return False
        bucket = reason if reason in PROBE_REASONS else OTHER_REASON
        if bucket == OTHER_REASON and reason != OTHER_REASON:
            self._log_reason_once(reason, f"non-contract failure counted as '{OTHER_REASON}'")
        self.consecutive += 1
        self.last_reason = bucket
        self.last_raw_reason = reason
        due = self.consecutive == self.threshold or \
            (self.consecutive > self.threshold and
             (self.consecutive - self.threshold) % self.emit_every == 0)
        if not due:
            return False
        self.emitted += 1
        payload = {
            "host": self.host,
            "scene": self.scene,
            "reason": bucket,
            "raw_reason": "" if bucket == reason else reason,
            "runtime_id": "" if self.rid is None else str(self.rid),
            "consecutive": self.consecutive,
            "code": RUNTIME_ID_MISSING if bucket == "id_missing" else "",
            "detail": f"runtime tags probe failed {self.consecutive} times in a row "
                      f"(reason={bucket}"
                      f"{'' if bucket == reason else f', raw_reason={reason}'}, host={self.host})",
        }
        try:
            self.sink(payload)
        except Exception as e:
            log.warning(f"runtime tags probe signal failed: {e}")
        return True

    def snapshot(self) -> dict:
        return {"host": self.host, "rid": self.rid, "consecutive": self.consecutive,
                "last_reason": self.last_reason, "last_raw_reason": self.last_raw_reason,
                "emitted": self.emitted, "threshold": self.threshold}