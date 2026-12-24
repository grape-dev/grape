from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.scene_custom_env import is_secret_name

ENVELOPE_PREFIX = "enc:v1:"

ENV_EXTRA_NOT_CONFIGURED = "ENV_EXTRA_NOT_CONFIGURED"
ENV_EXTRA_KEY_UNKNOWN = "ENV_EXTRA_KEY_UNKNOWN"
ENV_EXTRA_DECRYPT_FAILED = "ENV_EXTRA_DECRYPT_FAILED"
ENV_EXTRA_CRYPTO_UNAVAILABLE = "ENV_EXTRA_CRYPTO_UNAVAILABLE"
ENV_EXTRA_PLAINTEXT_INVALID = "ENV_EXTRA_PLAINTEXT_INVALID"

# 机器级静态 OV conf 路径（C2：共享引擎全任务共用一个 OV 账号）
_STATIC_OV_CONF_SUBPATH = os.path.join(".openviking", "ovcli.conf")

# 裸凭据名（不带约定后缀的常见凭据字段，如 password/token）——上行 env 时同样拦截
OAUTH_IDENTITY_PROVIDERS = ("gitcode", "github")

_BARE_SECRET_NAMES = {
    "token", "access_token", "password", "passwd", "secret", "pwd",
    "api_key", "apikey", "api-key", "ak", "sk", "key",
}


def is_env_secret_key(name: str) -> bool:
    if is_secret_name(name):
        return True
    return (name or "").strip().lower() in _BARE_SECRET_NAMES


# 读侧脱敏：键名命中 token/key/secret/password 等即占位（Issue #6083）。
# 不能只复用 is_secret_name——它按 `_KEY`/`_TOKEN` 后缀判定，覆盖不到
# `GRAPEKEY`、`GRAFANAKEY` 这类无下划线连写凭据名。
REDACTED_PLACEHOLDER = "[REDACTED]"
_SENSITIVE_ENV_SUBSTRINGS = (
    "token", "key", "secret", "password", "passwd", "credential",
    "authorization", "cookie",
)


def is_sensitive_env_key(name: str) -> bool:
    if is_env_secret_key(name):
        return True
    n = str(name or "").strip().lower()
    if not n:
        return False
    return any(s in n for s in _SENSITIVE_ENV_SUBSTRINGS)


def _redact_embedded_json(text: str):
    """Redact a JSON object/array string in place, or pass a plain string through.

    A component object can carry a secret under a non-sensitive-looking parent key
    (``AI_MODELS`` → ``{"image": {"key": ...}}``); redacting only the top-level key
    names would let the secret out. Non-JSON strings are ordinary values and are kept.
    """
    stripped = text.strip()
    if not stripped or stripped.startswith(ENVELOPE_PREFIX):
        return text
    if stripped[0] not in "{[":
        return text
    try:
        parsed = json.loads(stripped)
    except (TypeError, ValueError):
        return text
    if isinstance(parsed, (dict, list)):
        return json.dumps(_redact_env_value(parsed), ensure_ascii=False)
    return text


def _redact_env_value(value):
    if isinstance(value, dict):
        return _redact_env_mapping(value)
    if isinstance(value, list):
        return [_redact_env_value(v) for v in value]
    if isinstance(value, str):
        return _redact_embedded_json(value)
    return value


def _redact_env_mapping(env: dict) -> dict:
    out = {}
    for k, v in env.items():
        if is_sensitive_env_key(k):
            out[k] = REDACTED_PLACEHOLDER
        else:
            out[k] = _redact_env_value(v)
    return out


def redact_env_extra(env):
    if isinstance(env, dict):
        return _redact_env_mapping(env)
    if isinstance(env, list):
        return _redact_env_value(env)
    if isinstance(env, str):
        text = env.strip()
        if not text:
            return env
        if text.startswith(ENVELOPE_PREFIX):
            return env
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return REDACTED_PLACEHOLDER
        if isinstance(parsed, (dict, list)):
            return json.dumps(_redact_env_value(parsed), ensure_ascii=False)
        return REDACTED_PLACEHOLDER
    return env


def detect_static_ov_conf(home: str = "") -> str:
    home_dir = home or os.path.expanduser("~")
    path = os.path.join(home_dir, _STATIC_OV_CONF_SUBPATH)
    return path if os.path.isfile(path) else ""


def warn_static_ov_conf_once(home: str = "") -> str:
    path = detect_static_ov_conf(home)
    if path:
        log.warning(
            "static-ov-conf detected (C2 多用户混账号风险): %s —— 任务 OV 凭据已收敛到"
            " tk_ 兑换链路（服务端进程内持明文），请移除机器级静态 conf 并为成员配置"
            "凭据格子（PUT /api/orgs/{org_id}/ov-credentials/{user_id}）", path)
    return path



def encrypt_env_extra(env: dict) -> str:
    from src.domains.mgmt.auth.credential_crypto import encrypt
    payload = json.dumps(env or {}, ensure_ascii=False)
    try:
        sealed = encrypt(payload)
    except Exception as e:
        raise RuntimeError(f"env_extra 加密失败（拒绝明文落库）: {e}") from e
    return ENVELOPE_PREFIX + sealed


# ---------- M1-c（#3770）：明文行自愈 / 节流告警 / 计数 ----------

def _env_positive_int(name: str, default: int) -> int:
    try:
        v = int(float(os.environ.get(name, "") or default))
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


# 告警节流窗口（秒）：同一 (host, 行类型) 每进程每小时最多 1 条 WARNING（#3770）
PLAINTEXT_ALERT_INTERVAL_SEC = _env_positive_int(
    "GRAPE_ENV_EXTRA_PLAINTEXT_ALERT_INTERVAL_S", 3600)

# 明文行处理策略：
# - "heal"：就地自愈（需要行 id + runtime 库）；失败退化为报告；
# - "report"：不自愈，只计数 + 节流告警——调用方在同一操作里马上会以加密态回写该行
#   （如 sync_task_session_token）时用，避免 open 事务内嵌套写。
PLAINTEXT_POLICIES = ("heal", "report")

PLAINTEXT_ROW_KINDS = ("agent_tasks",)

_plaintext_alert_at: dict = {}
_plaintext_alert_lock = threading.Lock()

# 节流表上界（进程级）：长跑进程按明文行数会无界增长，故插入时先淘汰窗口外 key，
# 仍超上界再按最旧时间戳淘汰（LRU 上界）。
PLAINTEXT_ALERT_MAX_KEYS = _env_positive_int(
    "GRAPE_ENV_EXTRA_PLAINTEXT_ALERT_MAX_KEYS", 4096)
# 每 (host, 行类型) 每窗口的告警总量上限——行级粒度把「1 条/小时」放大为 N 条/小时，
# 保留一条聚合总量上限，避免整表明文时刷屏。
PLAINTEXT_ALERT_MAX_PER_HOST_KIND = _env_positive_int(
    "GRAPE_ENV_EXTRA_PLAINTEXT_ALERT_MAX_PER_HOST_KIND", 20)

_plaintext_alert_budget: dict = {}


def _alert_host() -> str:
    try:
        from src.kernel.host_identity import engine_host
        return engine_host() or "unknown"
    except Exception:
        return "unknown"


def reset_plaintext_alert_throttle() -> None:
    with _plaintext_alert_lock:
        _plaintext_alert_at.clear()
        _plaintext_alert_budget.clear()


def _prune_plaintext_alert_at(now: float) -> None:
    for _k in [k for k, ts in _plaintext_alert_at.items()
               if now - ts >= PLAINTEXT_ALERT_INTERVAL_SEC]:
        _plaintext_alert_at.pop(_k, None)
    overflow = len(_plaintext_alert_at) - PLAINTEXT_ALERT_MAX_KEYS + 1
    if overflow > 0:
        for _k, _ in sorted(_plaintext_alert_at.items(), key=lambda kv: kv[1])[:overflow]:
            _plaintext_alert_at.pop(_k, None)


def _plaintext_alert_budget_allows(host: str, kind: str, now: float) -> bool:
    window = [ts for ts in _plaintext_alert_budget.get((host, kind), ())
              if now - ts < PLAINTEXT_ALERT_INTERVAL_SEC]
    _plaintext_alert_budget[(host, kind)] = window
    return len(window) < PLAINTEXT_ALERT_MAX_PER_HOST_KIND


def _plaintext_alert_allowed(host: str, kind: str, row_id: str = "",
                             now: float | None = None) -> bool:
    ts = time.time() if now is None else now
    key = (host, kind, row_id or "*")
    with _plaintext_alert_lock:
        last = _plaintext_alert_at.get(key)
        if last is not None and ts - last < PLAINTEXT_ALERT_INTERVAL_SEC:
            return False
        if not _plaintext_alert_budget_allows(host, kind, ts):
            return False
        _prune_plaintext_alert_at(ts)
        _plaintext_alert_at[key] = ts
        _plaintext_alert_budget.setdefault((host, kind), []).append(ts)
        return True


def _record_plaintext(outcome: str) -> None:
    try:
        from src.domains.insight.observability import record_env_extra_plaintext_row
        record_env_extra_plaintext_row(outcome)
    except Exception as _obs_e:  # noqa: BLE001 - 观测失败只降级为 debug 日志，不拖垮读链路
        log.debug(f"env_extra plaintext 计数转发失败（outcome={outcome}）: {_obs_e}")


def record_env_extra_write_refused() -> None:
    _record_plaintext("write_refused")


def record_env_extra_plaintext(outcome: str) -> None:
    _record_plaintext(outcome)


# 解密失败 code 口径（#4367 C 计数器 / agent_tasks.errors.error_code 取值，**小写 snake**）：
# - env_extra_decrypt_failed：其余解密失败（密文损坏/cryptography 缺失/密钥拒发）。
# ⚠️ 与上方 #4368 读侧 status（大写 ENV_EXTRA_* 取值）是两套口径：常量名不得复用
# （同名重新赋值会让 status 被诊断 code 覆盖），映射见 ENV_EXTRA_DIAG_CODE_BY_STATUS。

ENV_EXTRA_UNKNOWN_KID = "env_extra_unknown_kid"
ENV_EXTRA_DIAG_DECRYPT_FAILED = "env_extra_decrypt_failed"

ENV_EXTRA_DIAG_CODE_BY_STATUS = {
    ENV_EXTRA_KEY_UNKNOWN: ENV_EXTRA_UNKNOWN_KID,
    ENV_EXTRA_DECRYPT_FAILED: ENV_EXTRA_DIAG_DECRYPT_FAILED,
    ENV_EXTRA_CRYPTO_UNAVAILABLE: ENV_EXTRA_DIAG_DECRYPT_FAILED,
}

_DECRYPT_DIAG_MESSAGES = {
    ENV_EXTRA_UNKNOWN_KID: (
        "env_extra envelope sealed with a kid missing from this process's key ring "
        "(often the public built-in dev key); task continues with an empty env — "
        "re-issue credentials and fix the writer's configs/security.json (Issue #4367)"),
    ENV_EXTRA_DIAG_DECRYPT_FAILED: (
        "env_extra envelope failed to decrypt; task continues with an empty env — "
        "re-issue credentials (Issue #4367)"),
}


def _record_decrypt_failure(code: str, kid: str = "") -> None:
    try:
        from src.domains.insight.observability import record_env_extra_decrypt_failure
        record_env_extra_decrypt_failure(code, kid)
    except Exception as _obs_e:  # noqa: BLE001 - 观测失败只降级为 debug 日志，不拖垮读链路
        log.debug(f"env_extra 解密失败计数转发失败（code={code}）: {_obs_e}")


def _persist_env_extra_decrypt_diag(task_id: str, code: str, kid: str,
                                    reason: str = "") -> None:
    if not task_id:
        return
    entry = {
        "error_code": code,
        "kid": (kid or "").strip()[:40] or "",
        "reason": (reason or "")[:500],
        "message": _DECRYPT_DIAG_MESSAGES.get(code, reason or code),
        "diagnostic": True,
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    try:
        with runtime_agent_tasks_write() as _db:
            cur = _db.cursor()
            cur.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = cur.fetchone()
            if not row:
                return
            existing: list = []
            if row[0]:
                try:
                    parsed = json.loads(row[0])
                    existing = parsed if isinstance(parsed, list) else [row[0]]
                except Exception:
                    existing = [row[0]]
            existing = [e for e in existing
                        if not (isinstance(e, dict) and e.get("error_code") == code)]
            existing = (existing + [entry])[-5:]
            cur.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                        (json.dumps(existing, ensure_ascii=False), task_id))
            _db.commit()
    except Exception as _diag_e:  # noqa: BLE001 - 诊断失败只降级 debug，不拖垮读链路
        log.debug(f"env_extra 解密失败诊断槽写入失败（task={task_id} code={code}）: {_diag_e}")


def _report_decrypt_failure(code: str, kid: str, *, task_id: str, error: Exception,
                            status: str = "", row_kind: str = "agent_tasks",
                            credential_id=None) -> None:
    if callable(credential_id):
        try:
            credential_id = credential_id()
        except Exception:  # noqa: BLE001 - 定位字段查询失败只降级为 "-"
            credential_id = None
    _record_decrypt_failure(code, kid)
    log.warning(
        "env_extra 解密失败（按空 env 处理，任务凭据需重新下发）: %s "
        "status=%s task_id=%s credential_id=%s host=%s kind=%s kid=%s code=%s —— "
        "kid 不在本进程密钥环时请统一 4 主控+worker 的 credential_keys（同一 kid 集合）；"
        "生产写路径已拒绝 dev 信封",
        error, status or "-", task_id or "-",
        credential_id if credential_id is not None else "-",
        _decrypt_alert_host(), row_kind or "agent_tasks", kid or "-", code)
    if task_id and not _nested_under_process_db_lock():
        _persist_env_extra_decrypt_diag(task_id, code, kid, reason=str(error))


@contextmanager
def runtime_agent_tasks_write():
    from src.kernel.owner_db import db_pair
    db, domain_lock = db_pair("runtime")
    try:
        from src.kernel import db_registry
        own_dsn = bool(db_registry.uses_own_dsn("runtime"))
    except Exception as _dom_e:  # noqa: BLE001 - 域判定失败按单库（连接回落进程库）执行
        own_dsn = False
        log.debug(f"runtime_agent_tasks_write: domain 路由判定失败，按单库 db_lock 执行: {_dom_e}")
    if own_dsn:
        with domain_lock:
            yield db
        return
    from src.kernel.session_manager import db_lock as _process_db_lock
    with _process_db_lock:
        yield db


def _nested_under_process_db_lock() -> bool:
    try:
        from src.kernel import db_registry
        if db_registry.uses_own_dsn("runtime"):
            return False
        from src.kernel.session_manager import db_lock as _process_db_lock
        is_owned = getattr(_process_db_lock, "_is_owned", None)
        return bool(is_owned and is_owned())
    except Exception:
        return False


def heal_env_extra_plaintext_row(row_id: str, sealed: str, *,
                                 row_kind: str = "agent_tasks",
                                 expected_raw: str | None = None) -> bool:
    kind = (row_kind or "agent_tasks").strip() or "agent_tasks"
    if not row_id or not sealed or kind not in PLAINTEXT_ROW_KINDS:
        return False
    cas = " AND env_extra=?" if expected_raw is not None else ""
    params = (sealed, row_id, expected_raw) if expected_raw is not None else (sealed, row_id)
    with runtime_agent_tasks_write() as db:
        cur = db.cursor()
        cur.execute(
            "UPDATE agent_tasks SET env_extra=? WHERE id=? "
            "AND env_extra IS NOT NULL AND env_extra<>'' "
            f"AND env_extra NOT LIKE 'enc:v1:%'{cas}",
            params)
        changed = (getattr(cur, "rowcount", 0) or 0) > 0
        db.commit()
    return changed


def _plaintext_report(outcome: str, *, task_id: str = "", kind: str = "agent_tasks",
                      env=None, err: str = "", agent_type: str = "") -> None:
    _record_plaintext(outcome)
    host = _alert_host()
    if not _plaintext_alert_allowed(host, kind, task_id):
        return
    keys = ",".join(sorted(env)) if isinstance(env, dict) and env else "-"
    log.warning(
        "env_extra: 存量明文落库行（C3）host=%s kind=%s row=%s agent=%s outcome=%s keys=%s%s —— "
        "读侧自愈%s；周期增量重加密见 Issue #4444；存量迁移 202611220003"
        "（issue2423-env-extra-encrypt-backfill）；同一 (host, 行类型, 行) 每小时最多 1 条告警，"
        "当前存量见 grape_env_extra_plaintext_rows_remaining、事件计数见 "
        "grape_env_extra_plaintext_rows_total",
        host, kind, task_id or "-", (agent_type or "-"), outcome, keys,
        (" err=" + err) if err else "",
        "失败或不可用" if outcome == "heal_failed" else "不适用",
    )


def _parse_env_json(text: str) -> dict:
    try:
        env = json.loads(text)
    except Exception:
        return {}
    return env if isinstance(env, dict) else {}


def _handle_plaintext_row(raw: str, *, task_id: str, row_kind: str,
                          plaintext_policy: str, agent_type: str = "") -> tuple[dict, str]:
    kind = (row_kind or "agent_tasks").strip() or "agent_tasks"
    policy = (plaintext_policy or "heal").strip().lower()
    if policy not in PLAINTEXT_POLICIES:
        policy = "heal"
    try:
        parsed = json.loads(raw)
    except Exception:
        parsed = None
    if not isinstance(parsed, dict):
        # 坏值（非 JSON 对象）：无法加密 → 保留原值，计数 + 节流告警
        _plaintext_report("unparseable", task_id=task_id, kind=kind,
                          agent_type=agent_type)
        return {}, ENV_EXTRA_PLAINTEXT_INVALID
    env = parsed
    if policy == "heal" and task_id:
        # QA #3770 Required：嵌套在 claim 的 db_lock 段内（单库/同域拓扑）时不自愈
        # ——heal 的 commit 会把外层未提交事务一并提交；降级为 report_only（只计数）。
        if _nested_under_process_db_lock():
            _plaintext_report("report_only", task_id=task_id, kind=kind, env=env,
                              agent_type=agent_type)
            return env, ""
        err = ""
        sealed = ""
        try:
            sealed = encrypt_env_extra(env)
        except Exception as e:
            err = type(e).__name__
        if sealed:
            try:
                changed = heal_env_extra_plaintext_row(
                    task_id, sealed, row_kind=kind, expected_raw=raw)
                if changed:
                    _record_plaintext("healed")
                else:
                    # rowcount=0：行已被并发路径加密/删除/覆盖——按 heal_skipped 计数
                    # （不告警）；若被覆盖为新明文，下一次读会再次自愈
                    _record_plaintext("heal_skipped")
                return env, ""
            except Exception as e:
                err = type(e).__name__
        _plaintext_report("heal_failed", task_id=task_id, kind=kind, env=env, err=err,
                          agent_type=agent_type)
        return env, ""
    # report 策略 / 无行 id（无 DB 写通道）：按设计不自愈——计数 + 节流告警
    # （QA #3770：与 heal_failed 分开计，heal_failed 不虚高）
    _plaintext_report("report_only", task_id=task_id, kind=kind, env=env,
                      agent_type=agent_type)
    return env, ""


def _decrypt_alert_host() -> str:
    try:
        from src.kernel.host_identity import engine_host
        return engine_host() or "unknown"
    except Exception:
        return "unknown"


def decrypt_env_extra_with_status(raw, *, task_id: str = "", row_kind: str = "agent_tasks",
                                  plaintext_policy: str = "heal",
                                  agent_type: str = "", credential_id=None) -> tuple[dict, str]:
    if isinstance(raw, dict):
        return raw, ""
    if not isinstance(raw, str) or not raw:
        return {}, ENV_EXTRA_NOT_CONFIGURED
    if not raw.startswith(ENVELOPE_PREFIX):
        return _handle_plaintext_row(raw, task_id=task_id, row_kind=row_kind,
                                     plaintext_policy=plaintext_policy,
                                     agent_type=agent_type)
    text = raw[len(ENVELOPE_PREFIX):]
    if text.lstrip().startswith("{"):
        # 开发模式（无 cryptography 库）信封内为明文 JSON（credential_crypto 降级）。
        # 坏明文/非 dict 不能静默回 {} + 空 status：读侧审计会误判成「环境为空」而
        # 不触发 degraded，故与存量明文坏值同口径返回 PLAINTEXT_INVALID。
        try:
            _dev_env = json.loads(text)
        except Exception:
            return {}, ENV_EXTRA_PLAINTEXT_INVALID
        if not isinstance(_dev_env, dict):
            return {}, ENV_EXTRA_PLAINTEXT_INVALID
        return _dev_env, ""
    from src.domains.mgmt.auth.credential_crypto import (
        KeyringConfigError, UnknownKeyError, decrypt)
    kid = text.split(":", 1)[0] if ":" in text else ""
    try:
        return _parse_env_json(decrypt(text)), ""
    except UnknownKeyError as e:
        _report_decrypt_failure(ENV_EXTRA_UNKNOWN_KID, getattr(e, "kid", "") or kid,
                                task_id=task_id, error=e,
                                status=ENV_EXTRA_KEY_UNKNOWN, row_kind=row_kind,
                                credential_id=credential_id)
        return {}, ENV_EXTRA_KEY_UNKNOWN
    except KeyringConfigError as e:
        _report_decrypt_failure(ENV_EXTRA_UNKNOWN_KID, kid, task_id=task_id, error=e,
                                status=ENV_EXTRA_KEY_UNKNOWN, row_kind=row_kind,
                                credential_id=credential_id)
        return {}, ENV_EXTRA_KEY_UNKNOWN
    except RuntimeError as e:
        _report_decrypt_failure(ENV_EXTRA_DIAG_DECRYPT_FAILED, kid, task_id=task_id, error=e,
                                status=ENV_EXTRA_CRYPTO_UNAVAILABLE, row_kind=row_kind,
                                credential_id=credential_id)
        return {}, ENV_EXTRA_CRYPTO_UNAVAILABLE
    except Exception as e:
        # Issue #4367 C：计数器让「env 被清空」可告警（deploy/alerts.yml
        # GrapeEnvExtraDecryptFailing），agent_tasks.errors 诊断槽记录 kid
        # （code=env_extra_decrypt_failed），供任务详情/追溯按行定位。
        # Issue #4368：同一处 WARNING 补齐 status/task_id/credential_id/host/kid。
        _kid = getattr(e, "kid", "") or kid
        _report_decrypt_failure(ENV_EXTRA_DIAG_DECRYPT_FAILED, _kid, task_id=task_id, error=e,
                                status=ENV_EXTRA_DECRYPT_FAILED, row_kind=row_kind,
                                credential_id=credential_id)
        return {}, ENV_EXTRA_DECRYPT_FAILED


def decrypt_env_extra(raw, *, task_id: str = "", row_kind: str = "agent_tasks",
                      plaintext_policy: str = "heal",
                      agent_type: str = "", credential_id=None) -> dict:
    env, _status = decrypt_env_extra_with_status(
        raw, task_id=task_id, row_kind=row_kind,
        plaintext_policy=plaintext_policy, agent_type=agent_type,
        credential_id=credential_id)
    return env


def resolve_env_extra_snapshot(raw, *, task_id: str = "", credential_id=None) -> tuple[dict, bool, str]:
    """worker 读侧统一入口：返回 (env, ok, status)。

    decrypt_env_extra 会吞掉异常（失败返回 {}），调用方无法据此判断失败；本函数用
    with_status 版本：status 非空即失败。dict/空值视为无需解密（ok=True）。
    """
    if isinstance(raw, dict):
        return dict(raw), True, ""
    if not raw:
        return {}, True, ""
    env, status = decrypt_env_extra_with_status(
        raw, task_id=task_id, row_kind="agent_tasks",
        plaintext_policy="report", credential_id=credential_id)
    if status:
        return {}, False, status
    return (env if isinstance(env, dict) else {}), True, ""


def use_api_env_snapshot(included, plain) -> tuple[dict, bool]:
    """服务端 /env 是否给出可用快照：只以 included 为准（空 dict 也是合法快照）。"""
    if not included:
        return {}, False
    return (dict(plain) if isinstance(plain, dict) else {}), True
