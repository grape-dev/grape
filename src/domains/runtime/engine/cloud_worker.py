#!/usr/bin/env python3

import asyncio
import json
import os
import sys
import time
import logging
import hashlib

log = logging.getLogger("cloud_worker")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


# 沙箱内 grape CLI 探测（）：技能命令全部经 `grape` 执行，沙箱没装 CLI
# 时任务必然失败且原因分散，故在物化前集中核对一次。候选额外覆盖镜像常见安装目录
# （/tmp/pylibs 等非登录 shell 的 PATH 之外），避免把「已装但不在 PATH」误判为缺失。
_SANDBOX_CLI_PROBE = (
    'for c in grape /tmp/pylibs/bin/grape /usr/local/bin/grape /opt/grape/.venv/bin/grape; do '
    'if command -v "$c" >/dev/null 2>&1 || [ -x "$c" ]; then echo "FOUND:$c"; '
    '"$c" --version 2>/dev/null | tail -1; exit 0; fi; done; exit 3')

#沙箱 CLI 探测超时（秒）：单次只读 `--version`，与端侧同能力探测
#`cli_version_guard.probe_cli_version(timeout=5.0)` 同口径，不另起猜测值
#（复审 B2/A8）。
_SANDBOX_CLI_PROBE_TIMEOUT_S = 5.0


def probe_sandbox_cli(sandbox) -> dict:
    """探测沙箱内 grape CLI 的存在性与版本；返回 ``{status,binary,version,detail}``。

    status: ok / missing / unknown（探测能力缺失或异常，不据此阻断）。
    """
    run = getattr(sandbox, "run_cmd", None)
    if run is None:
        return {"status": "unknown", "binary": "", "version": "",
                "detail": "sandbox has no run_cmd"}
    from src.domains.runtime.engine import cli_version_guard as _cv
    try:
        ec, out = run(_SANDBOX_CLI_PROBE, timeout=_SANDBOX_CLI_PROBE_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001 - 探测异常按 unknown 处理，不阻断
        return {"status": "unknown", "binary": "", "version": "", "detail": str(e)}
    text = (out or "").strip()
    if ec == 3 or not text.startswith("FOUND:"):
        return {"status": "missing", "binary": "", "version": "", "detail": text[:200]}
    lines = text.splitlines()
    binary = lines[0][len("FOUND:"):].strip()
    version = lines[1].strip() if len(lines) > 1 else ""
    # 版本门与端侧同一判据（复审 A8）：ok/stale/unknown 三态 + 拦截线。
    chk = _cv.check(version=version)
    chk_status = chk.get("status") or "unknown"
    status = chk_status if chk_status in ("ok", "stale", "unknown") else "unknown"
    return {"status": status, "binary": binary, "version": version,
            "floor": chk.get("floor") or "",
            "detail": chk.get("detail") or ""}
def _auto_template_probe_enabled() -> bool:
    """自动引擎探测开关（P0 默认关闭）：只有显式 1/true/yes/on 才开。

    自动探测会在 Worker 启动/上报时对每个模板各建一个沙箱（Cube 容量实打满），
    因此默认关闭：Probe 只由 Admin 显式触发（手动 Probe 能力不受影响）。
    单一开关 -- 所有自动探测调用点都必须过这个函数，不得各自读 env（历史上
    上报响应里的 ``auto_probe`` 分支绕过了 env 闸，重启即再建探针箱）。
    """
    return str(os.environ.get("CLOUD_WORKER_AUTO_TEMPLATE_PROBE", "0")).strip().lower() in (
        "1", "true", "yes", "on")



# P1-4 修复：fire-and-forget task 引用集，防 GC 回收
_pending_state_reports: set = set()

#text/reasoning 合并窗口上限（秒）。分片在内存里合并上报本身没问题，但窗口
#必须有界：服务端无进展判据只看 `task_messages`，缓冲一直不落盘就是静默——
#云沙箱轮的长推理/长输出会被判成「引擎流中断」（）。
# 20s 取在判据能收紧到的最小窗（3 × 心跳周期 = 90s）之下，任何判据配置都能看到
#至少两次落盘。
_LOG_MERGE_WINDOW_SECONDS = 20.0


def _merged_buffer_due(opened_at, now) -> bool:
    """合并缓冲是否已到落盘时限（`opened_at <= 0` = 没有缓冲）。

    单独具名是为了让「合并窗口有界」这件事在单测里可判：缓冲一直不落盘时，服务端
    无进展判据看到的就是静默——这是云沙箱轮长推理/长输出被判「引擎流中断」的形态。
    """
    try:
        _opened = float(opened_at or 0)
        _now = float(now)
    except (TypeError, ValueError):
        return False
    if _opened <= 0:
        return False
    return (_now - _opened) >= _LOG_MERGE_WINDOW_SECONDS

# [] 空载荷 error 帧观测：结构化日志 + 指标
# worker_error_frame_empty_total{engine,error_code}。注册失败降级 None，不阻断 dispatch；
# 重导入复用 registry 锚点，避免 DuplicateTimeseries 把计数置 None。
_WORKER_ERROR_FRAME_EMPTY_ANCHOR = "_grape_runtime_worker_error_frame_empty_total"
_worker_error_frame_empty_total = None
_ERROR_CODE_ALLOWLIST = frozenset({
    "empty_payload", "engine_error", "timeout", "killed", "oom", "crash", "other",
    # 凭据类失败进观测维度（此前一律归 other，认证问题在指标上不可见）
    "credential_username_mismatch",
})


def _get_error_frame_empty_counter():
    global _worker_error_frame_empty_total
    if _worker_error_frame_empty_total is not None:
        return _worker_error_frame_empty_total
    try:
        from src.domains.insight import public as _obs_public
        _reg = _obs_public.prometheus_registry()
        _existing = getattr(_reg, _WORKER_ERROR_FRAME_EMPTY_ANCHOR, None)
        if _existing is not None:
            _worker_error_frame_empty_total = _existing
            return _existing
        from prometheus_client import Counter
        _counter = Counter(
            "worker_error_frame_empty_total",
            "engine error frames received with empty payload (issue #4802)",
            ["engine", "error_code"], registry=_reg)
        try:
            setattr(_reg, _WORKER_ERROR_FRAME_EMPTY_ANCHOR, _counter)
        except Exception:  # noqa: BLE001 - 锚点失败不影响计数实例
            pass
        _worker_error_frame_empty_total = _counter
    except Exception as _e:  # noqa: BLE001 - 观测不可用不阻断任务
        log.warning(f"worker_error_frame_empty_total counter unavailable: "
                    f"{type(_e).__name__}: {_e}")
        _worker_error_frame_empty_total = None
    return _worker_error_frame_empty_total


def _inc_error_frame_empty(engine: str, error_code: str) -> None:
    _counter = _get_error_frame_empty_counter()
    if _counter is None:
        return
    try:
        _counter.labels(
            engine=str(engine or "").strip() or "unknown",
            error_code=_normalize_error_code(error_code)).inc()
    except Exception:  # noqa: BLE001 - 埋点失败不改变失败判定
        pass


def _normalize_error_code(code) -> str:
    _c = str(code or "").strip().lower()
    return _c if _c in _ERROR_CODE_ALLOWLIST else "other"


def _build_error_frame_result(data) -> dict:
    from src.domains.runtime.engine.payload_guard import redact as _redact
    _raw_frame = _redact(repr(data))[:500]
    if isinstance(data, dict):
        _raw_text = str(data.get("message") or data.get("error") or "").strip()
        _error_code = str(data.get("error_code") or "").strip()
        # [复审 Optional-1 脱敏顺序] 必须「先全文打码再取尾部」：先截断后打码时，
        # 截断点若落在凭据值内部，键名被截掉，而键值规则依赖键名匹配 →
        # 值片段原样外泄（实跑 stderr="token=<18 位值>"+1990×"z" 复现）。
        # 打码后的尾部天然 ≤2000B（占位符不含凭据），长度上限不变。
        _stderr_hint = _redact(str(data.get("stderr") or "").strip())[-2000:]
    else:
        _blank = data is None or (
            isinstance(data, (str, bytes, list, tuple, set, frozenset)) and not data)
        _raw_text = "" if _blank else str(data).strip()
        _error_code = ""
        _stderr_hint = ""
    _empty = not _raw_text
    if _empty:
        _error_code = _error_code or "empty_payload"
        _msg = (f"engine error frame with empty payload "
                f"(raw_type={type(data).__name__}, raw={_raw_frame})")
    else:
        _error_code = _error_code or "engine_error"
        _msg = _redact(_raw_text)
    if _stderr_hint:
        _msg = f"{_msg} | stderr: {_stderr_hint}"
    return {
        "_error": _msg,
        "_raw_frame": _raw_frame,
        "_error_frame": True,
        "_error_frame_empty": _empty,
        "_error_code": _normalize_error_code(_error_code),
    }


def _result_is_error(result) -> bool:
    from src.domains.runtime.engine.result_flags import result_is_error
    return result_is_error(result)


# 沙箱轮向上转发白名单——与直连执行同口径落 tool_finish
#（tool/tool_call_id/text 原样透传），供 agent_logs 按 id 与 tool_use join。
_FORWARD_EVENT_TYPES = ("step_start", "tool_use", "tool_result", "tool_finish", "error")


def _forward_event_message(evt_type, data):
    if evt_type in _FORWARD_EVENT_TYPES:
        return {"type": evt_type, "data": data}
    return None


def _bootstrap_log_detail(*, elapsed_ms, repo_state: str, repo_dir: str,
                          asset_root: str = "") -> str:
    """Issue #5452：bootstrap 耗时结构化日志字段（key=value，可检索）。

    ``repo_state`` ∈ ``empty``（repo 为空、可直接 clone）/ ``cloned``（复用已有
    ``.git`` 工作树）。字段顺序稳定，便于日志检索与 AC4 样本核对。
    """
    fields = [
        f"bootstrap_ms={int(elapsed_ms)}",
        f"bootstrap_repo_state={repo_state or 'unknown'}",
        f"bootstrap_repo_dir={repo_dir or '-'}",
    ]
    if asset_root:
        fields.append(f"bootstrap_asset_root={asset_root}")
    return " ".join(fields)


async def _cloud_repo_state(sandbox) -> str:
    """Issue #5452 AC4：repo 就绪状态探针（``cloned`` / ``empty`` / ``unknown``）。

    优先走 adapter 公共 ``repo_state()``；旧实现仅暴露私有 ``_is_repo_cloned``
    时兼容回退。探针缺席（DevBox / bwrap / NullSandbox）记 ``unknown``，不把
    「无法探测」写成「空目录可直接 clone」的伪事实（复审 F4）。
    """
    _public = getattr(sandbox, "repo_state", None)
    if callable(_public):
        try:
            return await asyncio.to_thread(_public)
        except Exception as _e:  # noqa: BLE001
            log.warning(f"bootstrap repo probe failed: {_e}")
            return "unknown"
    _probe = getattr(sandbox, "_is_repo_cloned", None)
    if not callable(_probe):
        return "unknown"
    try:
        return "cloned" if await asyncio.to_thread(_probe) else "empty"
    except Exception as _e:  # noqa: BLE001
        log.warning(f"bootstrap repo probe failed: {_e}")
        return "unknown"


# Python 版本守卫（和 agent.py 一致）
if sys.version_info < (3, 10):
    print(f"cloud_worker requires Python >= 3.10 (got {sys.version.split()[0]}).", file=sys.stderr)
    sys.exit(1)


def probe_retry_wait(*, pending: int, backoff: int, evidence_age: float,
                     evidence_ttl: int, evidence_refresh: int) -> int:
    _wait = max(int(backoff or 0), 1)
    if not pending:
        return _wait
    if float(evidence_age or 0) >= max(int(evidence_ttl or 0), 1):
        return min(_wait, max(int(evidence_refresh or 0), 1))
    return _wait


def _load_config() -> dict:
    config = {}
    config["provider"] = os.environ.get("CLOUD_WORKER_PROVIDER", "devbox")
    config["server_url"] = os.environ.get("CLOUD_WORKER_SERVER_URL", "http://127.0.0.1:3000")
    config["device_name"] = os.environ.get("CLOUD_WORKER_DEVICE_NAME", "")
    config["poll_interval"] = float(os.environ.get("CLOUD_WORKER_POLL_INTERVAL", "3"))
    # claim 长轮询 hold 秒数（0=关闭，退回客户端退避），默认与
    # RUNTIME_CLAIM_WAIT_SECONDS 一致。
    config["claim_wait_seconds"] = float(
        os.environ.get("CLOUD_WORKER_CLAIM_WAIT_SECONDS", "30"))
    config["heartbeat_interval"] = float(os.environ.get("CLOUD_WORKER_HEARTBEAT_INTERVAL", "15"))
    config["max_concurrent"] = int(os.environ.get("CLOUD_WORKER_MAX_CONCURRENT", "20"))
    config["tags"] = ["all"]
    # 心跳退避参数（可配置——避免硬编码，运维可按网络环境调优）

    config["refresh_base_interval"] = float(os.environ.get(
        "CLOUD_WORKER_REFRESH_BASE_INTERVAL",
        str(config.get("refresh_base_interval", 60))))
    config["refresh_fail_threshold"] = int(os.environ.get(
        "CLOUD_WORKER_REFRESH_FAIL_THRESHOLD",
        str(config.get("refresh_fail_threshold", 3))))
    config["refresh_max_interval"] = float(os.environ.get(
        "CLOUD_WORKER_REFRESH_MAX_INTERVAL",
        str(config.get("refresh_max_interval", 600))))

    # enabled 配置——环境变量优先，其次配置文件，默认 true
    config["enabled"] = os.environ.get(
        "CLOUD_WORKER_ENABLED",
        str(config.get("enabled", True)).lower(),
    ).lower() in ("true", "1", "yes")

    return config


def _expand_templates(templates: list[dict]) -> list[dict]:
    runtimes = []
    _used_slugs: dict = {}
    from src.domains.runtime.agents.sandbox.backends import get_adapter
    def _platform_priority(platform: str) -> int:
        adapter = get_adapter(platform)
        return getattr(adapter, "priority", 100) if adapter else 999
    def _re_slug(_s: str, max_len: int = 16) -> str:
        import re as _re
        _s = _re.sub(r"[^a-z0-9]+", "-", (_s or "").strip().lower()).strip("-")
        if not _s:
            return ""
        if len(_s) > max_len:
            _m = _re.search(r"(\d+)$", _s)
            _tail = _m.group(1) if _m else _s[-3:]
            _s = (_s[: max_len - len(_tail) - 1] + "-" + _tail)[:max_len].strip("-")
        return _s
    def _tpl_slug(t: dict) -> str:
        _s = _re_slug(t.get("name") or "")
        return _s or f"t{t.get('id', 0)}"
    for t in sorted(templates, key=lambda t: (
        _platform_priority(t.get("platform", "")),
        0 if t.get("scope") == "global" else 1,
        t.get("provider_id", 0),
        t.get("template_id", ""),
    )):
        _provider_id = t.get("provider_id", 0)
        # [范围由凭据承担] scope=凭据级(global/user/repo)；历史 'system' 值归一为 global
        _platform = t.get("platform", "")
        _scope = (t.get("scope", "global") or "global").lower()
        if _scope == "system":
            _scope = "global"
        if not _platform or _platform == "disabled":
            continue
        engines_raw = t.get("engines", "[]")
        try:
            _engines = json.loads(engines_raw) if isinstance(engines_raw, str) else (engines_raw or [])
        except Exception:
            _engines = []
        # [范围由凭据承担] agent_tags——全局凭据(global)参与池广播，用户/仓库级不参与
        _agent_tags = ["all"] if _scope == "global" else []
        _provider_name = t.get("provider_name", "") or _platform
        # [引擎名第三段=Provider 名] 用户裁决：平台名同质（都是 cubesandbox），
        # Provider 名（cube / cubesandbox-sbx-e2e）才是用户可辨的接入标识。
        # 规整化同 tpl_slug；空则回落平台名。Provider 改名 → 引擎名随 refresh 变
        # （同模板改名机制，diff 下线/新行注册，场景绑定时页面有预警提示）。
        _prov_s = _re_slug(_provider_name) or _platform
        _tpl_db_id = t.get("id", 0) or 0
        _tpl_s = _tpl_slug(t)
        # 批内 slug 撞名（两模板 name 规整后相同）→ t{db_id} 兜底
        if _tpl_s in _used_slugs and _used_slugs[_tpl_s] != _tpl_db_id:
            _tpl_s = f"t{_tpl_db_id}"
        _used_slugs[_tpl_s] = _tpl_db_id
        for _engine_type in _engines:
            _ri = json.dumps({
                "engine_type": _engine_type,
                "platform": _platform,
                "provider_id": _provider_id,
                "provider_name": _provider_name,
                "template_id": t.get("template_id", ""),
                "template_db_id": _tpl_db_id,
                "template_uid": t.get("template_uid", ""),
                "provider_uid": t.get("provider_uid", ""),
                "template_name": t.get("name", ""),
                "preinstalled": t.get("preinstalled", ""),
                "description": t.get("description", ""),
                "disk_size_mb": t.get("disk_size_mb", 0),
            })
            _rt_entry = {
                "name": f"{_engine_type}:{_tpl_s}:{_prov_s}:{_provider_id}",
                "version": "",
                "healthy": True,
                "installed": True,
                "cli_path": "",
                "provider": _provider_name,
                "runtime_type": "cloud",
                "runtime_info": _ri,
                "agent_tags": _agent_tags,
            }
            # 模型归因的「配置回落」路——注册 API 只读顶层 `rt["model"]`
            # （→ agent_runtimes.model_name，读 runtime_info.model_name 无效）。来源必须是
            # 真实模型：本 worker 从任务 env（服务端按引擎 LLM 凭据解析的 _LLM_MODEL）
            # 学到的快照；解析不出就**不写**（空=未上报，注册侧不覆盖既有值）。
            _model = _template_model(_engine_type)
            if _model:
                _rt_entry["model"] = _model
            runtimes.append(_rt_entry)
    return runtimes


# ===== Provider 配置拉取 + 缓存 + 降级 =====

_provider_configs: dict = {}
# [同机多实例 spec §6.1 + 锚简化 2026-11-04] 实例状态目录参数化——单锚 credential_uid 前 8 位。
# env 三值由安装脚本从 whoami 写入（worker 侧零重算，单一实现源头）。
# 无标识（裸跑/调试）→ 回退原全局路径，行为与现状一致（spec §十-4 裁定）。


def _cred_state_dir() -> str:
    key = os.environ.get("CLOUD_WORKER_CREDENTIAL_UID", "").strip()
    if not key:
        return "/var/lib/grape/cloud-worker"
    return f"/var/lib/grape/cloud-worker/workers/{key[:8]}"


def _provider_configs_cache_path() -> str:
    return os.path.join(_cred_state_dir(), "provider-configs.json")


def _ssl_cert_dir() -> str:
    return _cred_state_dir()


def _whoami_json_path() -> str:
    return os.path.join(_cred_state_dir(), "whoami.json")


def _probe_state_json_path() -> str:
    return os.path.join(_cred_state_dir(), "probe-state.json")

_PROBE_OUTBOX_LOCK = __import__("threading").Lock()
_PROBE_OUTBOX_MAX_ATTEMPTS = 10


def _probe_outbox_path() -> str:
    return os.path.join(_cred_state_dir(), "probe-results.jsonl")


def _probe_outbox_read() -> list[dict]:
    path = _probe_outbox_path()
    if not os.path.exists(path):
        return []
    out = []
    try:
        with _PROBE_OUTBOX_LOCK:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = (line or "").strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        if isinstance(rec, dict) and rec.get("job_id"):
                            out.append(rec)
                    except (ValueError, TypeError) as _be:  # 探测语义：坏行跳过，不拖垮整批
                        log.debug(f"[probe-job] outbox bad line skipped: {_be}")
                        continue
    except Exception as e:  # noqa: BLE001
        log.warning(f"[probe-job] outbox read failed: {e}")
    return out


def _probe_outbox_rewrite(records: list[dict]) -> None:
    path = _probe_outbox_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with _PROBE_OUTBOX_LOCK:
            with open(tmp, "w", encoding="utf-8") as f:
                for rec in records:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            try:
                os.chmod(path, 0o600)
            except Exception as _ce:  # 收尾尽力而为：权限收紧失败不影响已落盘结果
                log.debug(f"[probe-job] outbox chmod 0600 failed: {_ce}")
    except Exception as e:  # noqa: BLE001
        log.warning(f"[probe-job] outbox write failed: {e}")


def _probe_outbox_put(record: dict) -> None:
    records = [r for r in _probe_outbox_read() if r.get("job_id") != record.get("job_id")]
    records.append(record)
    _probe_outbox_rewrite(records)


def _probe_outbox_ack(job_id: str) -> None:
    records = [r for r in _probe_outbox_read() if r.get("job_id") != job_id]
    _probe_outbox_rewrite(records)


def _sandbox_server_cache_path() -> str:
    return os.path.join(_cred_state_dir(), "sandbox-server.json")


def _read_sandbox_server_cache() -> dict:
    try:
        import json as _json
        with open(_sandbox_server_cache_path(), "r") as f:
            _d = _json.load(f)
        return _d if isinstance(_d, dict) else {}
    except Exception:  # noqa: BLE001 - 无缓存/损坏: 空
        return {}


def _write_sandbox_server_cache(provider_id: "int | str", url: str) -> None:
    if not url:
        return
    import json as _json
    _key = str(provider_id or "")
    if not _key or _key == "0":
        return
    try:
        _d = _read_sandbox_server_cache()
        if _d.get(_key) == url:
            return
        _d[_key] = url
        os.makedirs(os.path.dirname(_sandbox_server_cache_path()), exist_ok=True)
        with open(_sandbox_server_cache_path(), "w") as f:
            _json.dump(_d, f)
        os.chmod(_sandbox_server_cache_path(), 0o600)
    except Exception as _e:  # noqa: BLE001 - 缓存写失败不影响主链
        log.warning(f"sandbox server cache write failed: {_e}")


def _sandbox_server_candidates(provider_id: "int | str", task: "dict | None" = None) -> list:
    cands, seen = [], set()

    def _add(u):
        v = str(u or "").strip().rstrip("/")
        if v and v not in seen:
            seen.add(v)
            cands.append(v)

    _add(os.environ.get("CLOUD_WORKER_SANDBOX_SERVER_URL"))
    _pc = _provider_configs.get(provider_id) or _provider_configs.get(str(provider_id)) or {}
    # provider 行经 adapter.normalize_db_config() 后，extra_config 的键被拍平到顶层
    # （cfg.update(_extra)，见 devbox.py/cubesandbox.py）；旧缓存与既有用例仍是 nested
    # 形态。两处都要读，否则 provider 显式配置的回连地址永远进不了候选——2026-12-24
    # devbox e2e 实测：DB/provider 里配了可达隧道地址，候选里却只有 stale cache。
    _add(_pc.get("sandbox_server_url"))
    _extra = (_pc.get("extra_config") or {}) if isinstance(_pc, dict) else {}
    if isinstance(_extra, dict):
        _add(_extra.get("sandbox_server_url"))
    _add(_read_sandbox_server_cache().get(str(provider_id)))
    if isinstance(task, dict):
        _add(task.get("sandbox_server_url"))
    _add(os.environ.get("CLOUD_WORKER_SERVER_URL"))
    _add(os.environ.get("RUNTIME_SERVER_URL"))
    return cands


def _sandbox_base_is_private(url: str) -> bool:
    import ipaddress as _ipa
    from urllib.parse import urlsplit as _us
    try:
        host = (_us(str(url or "")).hostname or "").lower()
    except Exception:  # noqa: BLE001 - 脏值不当私有网
        return False
    if not host:
        return False
    if host == "localhost" or host.startswith("127."):
        return True
    try:
        return _ipa.ip_address(host).is_private
    except ValueError:
        return False


_SANDBOX_SERVICE_BASE_ENV_KEYS = (
    "GRAPE_VCS_BASE_URL", "GRAPE_ISSUE_BASE_URL", "GRAPE_A2A_BASE_URL",
    "GRAPE_SERVER_URL", "RUNTIME_SERVER_URL",
)


def _normalize_service_base_env_to_winner(env: dict, winner: str) -> dict:
    if not winner:
        return env
    _normalized = {}
    for _key in _SANDBOX_SERVICE_BASE_ENV_KEYS:
        _val = (env.get(_key) or "").strip()
        if _val and _sandbox_base_is_private(_val):
            env[_key] = winner
            _normalized[_key] = _val
    if _normalized:
        try:
            import json as _json_src
            _sources = _json_src.loads(env.get("GRAPE_BASE_URL_SOURCES") or "{}")
            for _k, _old in _normalized.items():
                _sources[_k] = f"sandbox_winner_normalized(from {_old})"
            env["GRAPE_BASE_URL_SOURCES"] = _json_src.dumps(
                _sources, ensure_ascii=False, sort_keys=True)
        except Exception:  # noqa: BLE001 - 溯源失败不阻断归一
            pass
        log.info("cloud_worker: sandbox winner normalized service base env "
                 f"{sorted(_normalized)} -> {winner}")
    return env


async def _probe_sandbox_egress(sandbox, srv_env: dict) -> "tuple[bool, str, str]":
    import re as _re_probe
    base = ((srv_env or {}).get("GRAPE_SERVER_URL") or "").rstrip("/")
    probe_url = base + "/api/health" if base else ""
    run_cmd = getattr(sandbox, "run_command", None)
    if not probe_url or not callable(run_cmd):
        return False, "sandbox run_command unavailable", probe_url
    try:
        _pt = max(3, int(os.environ.get("CLOUD_WORKER_SANDBOX_PROBE_TIMEOUT", "60") or 60))
    except Exception:  # noqa: BLE001 - 脏值回落默认
        _pt = 60
    import shlex as _shlex_probe
    # 连接超时与总超时分开：-m 管总时长（历史裁定 60s），不可达目标不该让每个候选
    # 都等满 60s——--connect-timeout 8 让 connect 阶段快速失败并落到下一候选。
    try:
        _ct = max(1, min(_pt, int(os.environ.get(
            "CLOUD_WORKER_SANDBOX_PROBE_CONNECT_TIMEOUT", "8") or 8)))
    except Exception:  # noqa: BLE001 - 脏值回落 8s
        _ct = min(8, _pt)
    # 候选来自 env/provider 配置，未引用直接拼 curl 会因空格/元字符断探针（CS3-08）
    _probe_url_q = _shlex_probe.quote(probe_url)
    # -k：探测语义是「沙箱能不能到 grape API」而非「证书是否受信」；devbox 18443
    # 实测自签 CN=内网 IP，不带 -k 会把网络可达误判成 egress_blocked。
    # `; echo rc=` + -S：把 curl 退出码/错误文本留在可解析输出里，避免 SDK 在非零
    # 退出时抛异常只剩 "command exited with status 28"（真实原因全丢）。
    _probe_cmd = (
        f"curl -skS --connect-timeout {_ct} -m {_pt} -o /dev/null "
        f"-w 'http_code=%{{http_code}}' {_probe_url_q} 2>&1; echo \" rc=$?\"")
    try:
        probe = await asyncio.to_thread(
            lambda: run_cmd(_probe_cmd, timeout=_pt + 10))
        out = ""
        if hasattr(probe, "wait") and callable(getattr(probe, "wait")):
            _r = probe.wait()
            out = getattr(_r, "stdout", "") or ""
        elif isinstance(probe, tuple) and len(probe) >= 2:
            out = str(probe[1] or "")
        else:
            out = str(probe)
        _text = (out or "").strip()
        # 兼容旧输出（裸 http_code）与测试桩：优先精确标记，回落任意三位码。
        m = _re_probe.search(r"http_code=(\d{3})", _text) or _re_probe.search(r"(\d{3})", _text)
        _rcm = _re_probe.search(r"\brc=(\d+)\b", _text)
        _code = m.group(1) if m else ""
        _rc = _rcm.group(1) if _rcm else "?"
        if _code.startswith(("2", "3")):
            return True, f"HTTP {_code}", probe_url
        _tail = _text[-160:] if _text else ""
        return False, (f"grape API 不可达: HTTP {_code or 'refused/timeout'} "
                       f"(curl rc={_rc}) {probe_url} {_tail}").strip(), probe_url
    except Exception as _pe:  # noqa: BLE001 - 探针自身失败也算不可达
        return False, str(_pe), probe_url


# 探测缓存 TTL（依据 issue-4453 spec §5 关键设计值表：PROBE_CACHE_TTL 默认 86400s）。
# negative-cache 命中即跳过本轮建箱探测，86400 覆盖一天内模板未变化的常态，避免每轮
# 20-40s×N 模板的探测开销；模板变化时由 refresh 主动失效，TTL 仅作兜底。
PROBE_CACHE_TTL_DEFAULT = 86400


def _probe_cache_ttl() -> int:
    try:
        return max(1, int(os.environ.get("PROBE_CACHE_TTL", str(PROBE_CACHE_TTL_DEFAULT))))
    except Exception:  # noqa: BLE001 - 脏值按默认
        return PROBE_CACHE_TTL_DEFAULT


def _current_worker_version() -> str:
    try:
        from src.domains.runtime.engine.agent import _read_local_worker_version
        from src.kernel.worker_package import normalize_worker_version
        return normalize_worker_version(_read_local_worker_version() or "")
    except Exception as _ve:  # noqa: BLE001 - 读不到版本不阻断探测
        log.warning(f"[engine-probe] worker version read failed: {_ve}")
        return ""


def _probe_cache_write_version(cur_version: str) -> str:
    if cur_version:
        return cur_version
    try:
        with open(_probe_state_json_path(), "r") as f:
            _old = json.load(f) or {}
        if isinstance(_old, dict):
            return str(_old.get("worker_version") or "").strip()
    except Exception:  # noqa: BLE001 - 无旧文件/坏文件按空
        pass
    return ""


def _load_probe_cache(cur_version: str) -> tuple[dict, str, int]:
    import datetime as _dt

    try:
        with open(_probe_state_json_path(), "r") as f:
            _raw = json.load(f) or {}
    except FileNotFoundError:
        return {}, "", 0
    except Exception as _e:  # noqa: BLE001 - 坏文件按空缓存（下次探测会重写）
        log.warning(f"[engine-probe] probe-cache unreadable, treating as empty: {_e}")
        return {}, "", 0

    _templates = (_raw.get("templates") or {}) if isinstance(_raw, dict) else {}
    if not _templates:
        return {}, "", 0

    _cached_ver = str((_raw.get("worker_version") or "")).strip() if isinstance(_raw, dict) else ""
    if not _cached_ver:
        return {}, "worker_version (missing)", 0
    if not cur_version:
        log.warning("[engine-probe] worker.version 读取为空——缓存版本键无法比对，"
                    "本次沿用缓存（不作废，避免每次重启全量重探）")
    elif _cached_ver != cur_version:
        return {}, f"worker_version old={_cached_ver} new={cur_version}", 0

    _ttl = _probe_cache_ttl()
    _now = _dt.datetime.now(_dt.timezone.utc)
    _kept: dict = {}
    _pruned = 0
    for _tid, _entry in _templates.items():
        _pa = str((_entry or {}).get("probed_at") or "")
        if _pa:
            try:
                _padt = _dt.datetime.fromisoformat(_pa)
                if _padt.tzinfo is None:
                    _padt = _padt.replace(tzinfo=_dt.timezone.utc)
                if (_now - _padt).total_seconds() > _ttl:
                    _pruned += 1
                    continue
            except Exception:  # noqa: BLE001 - 时间不可解析按超期剔除（宁重探不回放过期结果）
                _pruned += 1
                continue
        else:
            _pruned += 1
            continue
        _kept[_tid] = _entry
    if _pruned:
        log.info(f"[engine-probe] probe-cache TTL({_ttl}s): dropped {_pruned} expired "
                 f"template entr(y/ies), {len(_kept)} kept")
    return _kept, "", _pruned


def _prepare_artifacts(provider_configs: dict) -> None:
    from src.domains.runtime.agents.sandbox.backends import get_adapter
    for _pid, _cfg in provider_configs.items():
        _platform = _cfg.get("platform", "")
        if not _platform:
            continue
        adapter = get_adapter(_platform)
        if not adapter:
            continue
        from src.domains.runtime.agents.sandbox.backends.api import cert_artifact_key
        adapter.prepare_artifacts(_cfg, _ssl_cert_dir(), cert_artifact_key(_pid, _cfg))


def _write_provider_configs_cache(configs: dict) -> None:
    try:
        import json as _json
        from src.kernel.crypto import encrypt as _encrypt
        _safe = {}
        for _prov, _cfg in configs.items():
            _safe_cfg = dict(_cfg)
            _api_key = _safe_cfg.get("api_key", "")
            if _api_key:
                try:
                    _safe_cfg["api_key"] = _encrypt(_api_key)
                except Exception as _e:
                    log.warning(f"provider configs cache encrypt failed for {_prov}: {_e}")
                    _safe_cfg["api_key"] = ""
            _safe[_prov] = _safe_cfg
        os.makedirs(os.path.dirname(_provider_configs_cache_path()), exist_ok=True)
        old_umask = os.umask(0o077)
        try:
            with open(_provider_configs_cache_path(), "w") as f:
                _json.dump(_safe, f)
            os.chmod(_provider_configs_cache_path(), 0o600)
        finally:
            os.umask(old_umask)
    except Exception as e:
        log.warning(f"provider configs cache write failed: {e}")


def _read_whoami_cache() -> dict:
    try:
        import json as _json
        with open(_whoami_json_path(), "r") as f:
            return _json.load(f) or {}
    except Exception:
        return {}


def _write_whoami_cache(data: dict) -> None:
    try:
        import json as _json
        _p = _whoami_json_path()
        import os as _os
        _os.makedirs(_os.path.dirname(_p), exist_ok=True)
        _safe = {k: data.get(k, "") for k in
                 ("credential_id", "name", "cred_type", "platform", "scope", "credential_uid")}
        with open(_p, "w") as f:
            _json.dump(_safe, f, ensure_ascii=False, indent=1)
        _os.chmod(_p, 0o600)
    except Exception as e:
        log.warning(f"[whoami] cache write failed: {e}")


async def _whoami_follow_and_guard(client) -> None:
    try:
        fresh = await client.whoami()
    except RuntimeError as _we:
        # 网络类失败（非 401）——whoami 内部已重试, 跳过本轮（调用方不计数）
        if "401" in str(_we) or "403" in str(_we) or "revoked" in str(_we).lower():
            raise
        return
    if not fresh.get("credential_id"):
        return
    cached = _read_whoami_cache()
    # [锚简化 2026-11-04 用户裁定] server_instance 防串台自校验退役——实例键已换
    # credential_uid 单锚（全局唯一），不同主控的凭据 uid 必不同 → 目录必不同，
    # 「误写别人实例目录」不可达；mismatch 场景随之消失。
    if cached.get("credential_id") and cached.get("name") and cached.get("name") != fresh.get("name"):
        log.info(f"credential renamed: {cached['name']} -> {fresh.get('name')} (auto-follow, dir/service unchanged)")
    _write_whoami_cache(fresh)


def _read_provider_configs_cache() -> dict:
    try:
        import json as _json
        from src.kernel.crypto import decrypt as _decrypt
        with open(_provider_configs_cache_path(), "r") as f:
            _raw = _json.load(f)
        _result = {}
        for _prov, _cfg in _raw.items():
            _cfg_dec = dict(_cfg)
            _api_key_enc = _cfg_dec.get("api_key", "")
            if _api_key_enc:
                try:
                    _cfg_dec["api_key"] = _decrypt(_api_key_enc)
                except Exception as _e:
                    log.warning(f"provider configs cache decrypt failed for {_prov}: {_e}")
                    _cfg_dec["api_key"] = ""
            try:
                _pid = int(_prov)
            except (ValueError, TypeError):
                _pid = _prov
            _result[_pid] = _cfg_dec
        return _result
    except Exception:
        return {}


async def _fetch_provider_configs(client) -> dict:
    global _provider_configs
    try:
        configs = await client.get_provider_configs()
        if configs:
            _provider_configs = configs
            _prepare_artifacts(configs)
            _write_provider_configs_cache(configs)
            return configs
    except Exception as e:
        log.warning(f"provider configs fetch failed: {e}")
    if _provider_configs:
        log.info("provider configs: using in-memory cache (fetch failed)")
        return _provider_configs
    _cached = _read_provider_configs_cache()
    if _cached:
        _provider_configs = _cached
        log.info("provider configs: using disk cache (fetch failed, no memory cache)")
        return _cached
    log.warning("provider configs: no cache available, providers will fallback to local config files")
    return {}


async def _refresh_provider_configs(client):
    global _provider_configs
    try:
        new_configs = await client.get_provider_configs()
        if new_configs and new_configs != _provider_configs:
            _provider_configs = new_configs
            _prepare_artifacts(new_configs)
            _write_provider_configs_cache(new_configs)
            # 配置变更 → 更新 sandbox_manager 的 provider_configs + 清空 Provider 实例缓存
            # set_provider_configs 更新配置字典（下次 prepare 用新配置创建 Provider）
            # invalidate_provider_cache 清空已缓存的 Provider 实例（用旧配置创建的）
            # 两者缺一不可：只 set 不 invalidate → 旧 Provider 实例还在用旧配置
            # 只 invalidate 不 set → 新 Provider 从旧 _provider_configs 创建
            try:
                from src.domains.runtime.agents.sandbox import sandbox_manager as _sm
                _sm.set_provider_configs(new_configs)
                _sm.invalidate_provider_cache()
            except Exception:
                pass
            log.info(f"provider configs refreshed: {list(new_configs.keys())}")
    except Exception as e:
        log.warning(f"provider configs refresh failed: {e}, using cached configs")



# ===== 引擎模型快照（归因用）=====
# 引擎类型 → 本 worker 从任务 env 看到过的真实模型名（服务端按引擎 LLM 凭据解析的
# `_LLM_MODEL`）。模板注册把它作为顶层 `model` 上报 → agent_runtimes.model_name →
# 事件详情 engine_model 的「配置回落」（source=config）。没有真实来源就不写。
_engine_model_snapshot: dict = {}


def _remember_engine_model(engine_type: str, model: str) -> None:
    _et = (engine_type or "").strip().lower()
    _m = (model or "").strip()
    if _et and _m:
        _engine_model_snapshot[_et] = _m


def _template_model(engine_type: str) -> str:
    """该引擎类型当前已知的真实模型（未知返回空串——注册侧不写，不编造）。

    只认任务 env 快照（服务端按引擎 LLM 凭据解析的 `_LLM_MODEL`）——
    worker 进程所在主机（本地注册）与云沙箱实例共用这份快照；云沙箱内
    引擎的配置不在 worker 主机上，**绝不读主机 ~/.dsh、~/.atomcode 冒充
    沙箱引擎模型**。没有真实来源就不写。
    """
    _et = (engine_type or "").strip().lower()
    return _engine_model_snapshot.get(_et, "")


def _ri_template_name(task: dict) -> str:
    try:
        import json as _j
        _ri_raw = (task or {}).get("runtime_info") or "{}"
        _ri = _j.loads(_ri_raw) if isinstance(_ri_raw, str) else (_ri_raw or {})
        return _ri.get("template_name", "") or ""
    except Exception:
        return ""


class _CloudUsageReporter:

    def __init__(self, client, task_id: str, engine: str, cwd: str = "",
                 session_id: str = "", task_model: str = "", warn=None):
        self.client = client
        self.task_id = task_id or ""
        self.engine = (engine or "").strip().lower()
        self.task_model = (task_model or "").strip()
        self.warn = warn
        self.export_failures: list = []
        self._sent_keys: set = set()
        self._collector = None
        try:
            from src.domains.runtime.engine.usage_collect import UsageCollector
            # cloud=True：账本只认沙箱内路径，绝不回落到 worker 主机 `~`（那是别的运行的账本）
            self._collector = UsageCollector(self.engine, cwd=cwd, session_id=session_id,
                                            cloud=True)
            self._collector.start()
        except Exception as e:
            self._collector = None
            log.warning(f"[usage] collector init failed task={self.task_id} engine={self.engine}: {e}")

    def feed(self, evt_type: str, data) -> dict | None:
        if self._collector is None:
            return None
        try:
            return self._collector.feed(evt_type, data)
        except Exception as e:
            log.warning(f"[usage] feed failed task={self.task_id}: {e}")
            return None

    def payload(self, rec: dict) -> dict:
        from src.domains.runtime.engine.agent import _usage_payload
        from src.domains.runtime.engine.usage_collect import model_unknown
        payload = _usage_payload(rec, self.engine)
        # 引擎（如 hermes 的部分版本）没在 usage 记录里带 model 时，用服务端为本次任务
        # 解析下发的真实模型快照（_LLM_MODEL）补齐 —— 该值就是沙箱内引擎实际配置的模型，
        # 属于真实来源，不是编造；usage 记录自带 model 时以记录为准（用量优先）。
        # _usage_payload 已把取不到的 model 归一哨兵（），快照可补
        # 真名时优先真名，两者皆缺时保持哨兵。
        if (not payload.get("model") or payload.get("model") == model_unknown()) and self.task_model:
            payload["model"] = self.task_model
        return payload

    @staticmethod
    def _key(payload: dict) -> tuple:
        try:
            turn = int(payload.get("turn") or 0)
        except (TypeError, ValueError):
            turn = 0
        return (payload.get("source") or "", payload.get("model") or "", turn)

    async def report(self, rec: dict) -> bool:
        payload = self.payload(rec)
        try:
            await self.client.report_usage(self.task_id, payload)
        except Exception as e:
            log.warning(f"[usage] report failed task={self.task_id} key={self._key(payload)}: {e}")
            return False
        self._sent_keys.add(self._key(payload))
        return True

    async def feed_and_report(self, evt_type: str, data) -> bool:
        rec = self.feed(evt_type, data)
        if rec is None:
            return False
        return await self.report(rec)

    async def export_ledgers(self, sandbox) -> int:
        if self._collector is None or sandbox is None:
            return 0
        try:
            get_home = getattr(sandbox, "get_home", None)
            if callable(get_home):
                _home = await asyncio.to_thread(get_home)
                self._collector.sandbox_home = str(_home or "").strip()
        except Exception as e:
            log.warning(f"[usage] sandbox home resolve failed task={self.task_id}: {e}")
        exported = 0
        for spec in self._collector.ledger_export_specs():
            path = spec.get("remote_path") or ""
            name = spec.get("local_name") or ""
            if not path or not name:
                continue
            try:
                blob = await asyncio.to_thread(sandbox.read_file_bytes, path)
            except Exception as e:
                msg = f"ledger export failed mode={spec.get('mode')} path={path}: {e}"
                self.export_failures.append(msg)
                log.warning(f"[usage] {msg} task={self.task_id}")
                await self._warn(f"[usage] {msg} task={self.task_id}")
                continue
            if not blob:
                log.info(f"[usage] ledger absent/empty task={self.task_id} path={path}")
                continue
            if self._collector.accept_exported(name, blob):
                exported += 1
        return exported

    async def _warn(self, detail: str) -> None:
        if not self.warn:
            return
        try:
            await self.warn("usage_ledger_export_fail", detail)
        except Exception:
            pass

    async def drain(self, session_id: str = "") -> int:
        if self._collector is None:
            return 0
        try:
            recs = self._collector.finish(session_id=session_id)
        except Exception as e:
            log.warning(f"[usage] drain collect failed task={self.task_id}: {e}")
            return 0
        sent = 0
        for rec in recs:
            payload = self.payload(rec)
            if self._key(payload) in self._sent_keys:
                continue
            if await self.report(rec):
                sent += 1
        if sent:
            log.info(f"[usage] drain sent {sent} record(s) task={self.task_id} engine={self.engine}")
        return sent


# [] LLM 凭据注入瞬时失败（env_error）有限重试参数：
# 现网观测窗口内绝大多数失败为瞬时（重试一次即恢复），无上限重试会放大量真实凭据
# 故障。最终值待登记：<undecided: 需 env_error 发生率与恢复时延分布测量>。
# 退避表供测试 monkeypatch 置 0，避免用例真实 sleep。
# 临时默认（env 可覆盖）：测量完成前以默认值生效，登记于 docs/issue-4783 计划文档
# <undecided: 需 env_error 发生率与恢复时延分布测量>
LLM_CRED_ENV_ERROR_RETRIES = max(0, int(os.environ.get("CLOUD_WORKER_LLM_CRED_RETRIES", "2")))
_LLM_CRED_RETRY_BACKOFF_SECONDS = tuple(
    float(x) for x in os.environ.get(
        "CLOUD_WORKER_LLM_CRED_BACKOFF_SECONDS", "2.0,4.0").split(",") if x.strip())


def _is_global_llm_source_violation(task_env: dict) -> bool:
    """全局任务只允许系统 LLM 凭据；source 非 system 即违约。

    仅判断，不读 key；worker 在建箱前失败并返回 LLM_GLOBAL_CRED_VIOLATION。
    """
    return (str(task_env.get("llm_scope") or "").lower() == "global"
            and str(task_env.get("llm_cred_source") or "") != "system")


async def _get_task_env_with_retry(client, tid: str, _log, _extras=None):
    def _diag_line(te: dict, attempt: int) -> str:
        return (f"source={te.get('llm_cred_source', '')} task={tid} "
                f"stage={te.get('llm_cred_stage', '')} "
                f"cause={te.get('llm_cred_cause', '')} attempt={attempt}")

    async def _fetch():
        _fn = getattr(client, "get_task_env_full_with_extra", None)
        if _fn is None:  # 兼容只实现旧 get_task_env_full 的调用方/测试 stub
            return await client.get_task_env_full(tid), False, {}
        return await _fn(tid)

    attempts = 1
    diag_lines = []
    task_env, _inc, _plain = await _fetch()
    while (task_env.get("llm_cred_missing")
           and task_env.get("llm_cred_source") == "env_error"
           and attempts <= LLM_CRED_ENV_ERROR_RETRIES):
        diag_lines.append(_diag_line(task_env, attempts))
        await _log("llm_cred_missing",
                   f"retrying credential injection ({attempts}/{LLM_CRED_ENV_ERROR_RETRIES}): "
                   f"{diag_lines[-1]}")
        _backoff = _LLM_CRED_RETRY_BACKOFF_SECONDS[
            min(attempts - 1, len(_LLM_CRED_RETRY_BACKOFF_SECONDS) - 1)]
        await asyncio.sleep(_backoff)
        attempts += 1
        task_env, _inc, _plain = await _fetch()
    if task_env.get("llm_cred_missing"):
        # 末轮失败也留痕（重试耗尽时每轮诊断都在 diag_lines/task_messages 里）
        diag_lines.append(_diag_line(task_env, attempts))
    if _extras is not None:
        _extras["env_extra_included"] = bool(_inc)
        _extras["env_extra_plain"] = _plain if isinstance(_plain, dict) else {}
    return task_env, attempts, diag_lines


def _resolve_max_exec_seconds(policy: dict | None, task_timeout: int) -> int:
    max_exec = int(task_timeout)
    if policy:
        raw_total = policy.get("total_budget")
        if raw_total is not None:
            try:
                max_exec = int(round(float(raw_total)))
            except (TypeError, ValueError):
                max_exec = int(task_timeout)
    if max_exec < int(task_timeout):
        max_exec = int(task_timeout)
    return max_exec


def _task_cloud_platform(task):
    """解析任务实际使用的云沙箱平台名（sandbox_provider → runtime_info.platform → provider_id 配置）。"""
    _platform = str((task or {}).get("sandbox_provider") or "").strip()
    if _platform:
        return _platform
    _ri = (task or {}).get("runtime_info")
    if isinstance(_ri, str):
        try:
            import json as _json
            _ri = _json.loads(_ri)
        except Exception as _e:
            # QA CS3-02（三轨审查）：解析失败留痕，不静默吞
            log.debug(f"task runtime_info not JSON, platform probe fallback: {_e}")
            _ri = {}
    if isinstance(_ri, dict):
        from src.domains.runtime.public import runtime_info_platform
        _platform = runtime_info_platform(_ri)
        if _platform:
            return _platform
        _pid = _ri.get("provider_id")
        if _pid is not None:
            # F7：runtime_info 里 provider_id 可能为字符串（JSON 下发），
            # _provider_configs 以 int id 索引——裸 get(str) 落空 → 平台解析空 → 误降级。
            for _key in (_pid, int(_pid) if str(_pid).isdigit() else None):
                if _key is not None and _key in _provider_configs:
                    return str((_provider_configs.get(_key) or {}).get("platform") or "").strip()
    return ""


def _provider_materializes_repo(platform: str) -> bool:
    """平台能力判定：该云沙箱建箱期是否物化仓库工作树（存在 `.git`）。

    Issue #5398 F2：降级判据不能只看 `runtime_type=cloud`——devbox 等平台
    建箱期 `configure_repo` → `_clone_repo()` 真会 git clone，工作目录有仓库，
    门禁可复跑；只有不物化仓库的平台才降级。能力由 adapter 的
    `materializes_repo` 声明，避免把平台名硬编码进执行层。

    Issue #5398 F7 单源：改经注册表的 `get_adapter_unfiltered`（不受部署开关
    `GRAPESANDBOX_DISABLED_PLATFORMS` 过滤）——任务若已路由到该平台，其能力
    声明仍应生效（不能因「本机默认下架」而误判为无工作树）；平台名→adapter
    的解析与注册表/drift 守卫同源，不再 importlib 二次实现。
    """
    if not platform or not platform.isidentifier():
        return False
    try:
        from src.domains.runtime.agents.sandbox.backends import get_adapter_unfiltered
        adapter = get_adapter_unfiltered(platform)
        return bool(adapter is not None and getattr(adapter, "materializes_repo", False))
    except Exception as _e:
        log.warning(f"sandbox provider capability lookup failed for {platform}: {_e}")
        return False


def _degrade_delivery_head_check_for_no_worktree(task, env):
    """Issue #5398: 云沙箱未物化仓库时显式降级 PR 订阅 QA 门禁。

    只有「实际无仓库工作树」的平台才降级（按 adapter `materializes_repo` 能力，
    见 Issue #5398 F2），禁止只凭 `runtime_type=cloud` 一刀切；devbox 等建箱期
    真克隆仓库的平台保持门禁复跑。

    已由派发侧写入的 `GRAPE_DELIVERY_HEAD_CHECK`（如更强的
    `degraded_unverified`/`pr_query_failed`）不得被无条件改写（Issue #5398 F4）。

    Returns:
        head sha 字符串（可能为空）表示本次已降级；None 表示平台有工作树或已有降级标记。
    """
    from src.domains.runtime.engine import repogit as _rg

    if _provider_materializes_repo(_task_cloud_platform(task)):
        return None
    if (env.get(_rg.DELIVERY_HEAD_CHECK_ENV) or "").strip():
        return None
    head_sha = (env.get("GRAPE_REVIEW_HEAD_SHA") or "").strip()
    env[_rg.DELIVERY_HEAD_CHECK_ENV] = _rg.DELIVERY_HEAD_CHECK_DEGRADED_NO_WORKTREE
    env.setdefault(_rg.DELIVERY_ALTERNATIVE_KIND_ENV, _rg.DELIVERY_ALT_API_ONLY)
    return head_sha


def _delivery_head_check_degrade_line(head_sha: str) -> str:
    """观测行正文（Issue #5398 F6）：字段/顺序单源，避免字符串各自漂移。"""
    from src.domains.runtime.engine import repogit as _rg
    return (f"{_rg.DELIVERY_HEAD_CHECK_DEGRADED_NO_WORKTREE} "
            f"kind={_rg.DELIVERY_ALT_API_ONLY} head={head_sha or '-'} "
            f"reason={_rg.DELIVERY_REASON_NO_WORKTREE}")


def _warn_if_report_rejected(result, sandbox_id: str) -> None:
    """sandbox-status 上报被台账拒绝时留痕（CS7-10）。

    端点只推进 live 行：非 live（killed / kill_failed / lost / stale / orphaned）的续租
    上报会返回 ``applied=false`` 并回带台账当前状态。客户端没有第二次读台账，结论就在
    这次响应里——静默丢弃会让「续租被拒」只表现为台账时间不前进。
    """
    if isinstance(result, dict) and result.get("applied") is False:
        log.warning(f"sandbox-status: renewal rejected for {sandbox_id or '-'}: "
                    f"ledger state={result.get('state') or '-'}")


def _sanitize_env_repo_full_name(env: dict, repo_key: str) -> str:
    """拒绝注入 env 里的非法 ``REPO_FULL_NAME``（Issue #7350），返回写入后的值。

    账号名/纯属主名按 ``repo_key`` 回退合法全名；repo_key 也拆不出时落空串（拒绝
    注入），不再保留原非法值。空/伪仓库原样返回，不计入指标。
    """
    if not isinstance(env, dict):
        return ""
    current = str(env.get("REPO_FULL_NAME") or "").strip()
    if not current:
        return current
    from src.kernel.repo_key import sanitize_injected_repo_full_name
    env["REPO_FULL_NAME"] = sanitize_injected_repo_full_name(
        current, repo_key, source="cloud_worker")
    return env["REPO_FULL_NAME"]


from src.kernel.env_values import env_flag_on as _broker_env_flag_on


def _merge_snapshot_env(fresh: dict, snapshot: dict) -> dict:
    """快照铺底、本次 /env 的新鲜值覆盖：快照里的旧 token 不得盖掉刚下发的新值。"""
    merged = dict(snapshot)
    merged.update(fresh)
    return merged


async def _cloud_execute_task(client, task, engine_name: str = ""):
    import time as _time
    from src.domains.runtime.engine.agent import backend_for_engine
    from src.domains.runtime.agents.executor import get_backend

    tid = task.get("id", "")
    _engine_tag = f"|engine:{engine_name}" if engine_name else ""

    # [内部缺陷编号脱敏·410中止] 410 中止契约（云路径）。client.report_messages 三态：None=任务
    # 已终态（410 Gone / 服务端确认 failed/cancelled/completed），调用方应中断执行——
    # 本机路径 agent.py _abort_task_terminal 有完整实现，云路径此前在 _log 与主循环
    # 全部 `except Exception: pass` 吞掉 None：判死/终止的云任务在箱内继续烧槽位+token
    # （provider max_sandboxes=1 时堵死后续任务）。此处统一包装：None → 置 _task_gone，
    # 主循环检测后中止执行并走既有 kill 箱收尾（finally _sandbox.kill()）。
    _task_gone = asyncio.Event()
    _GONE_RESULT = {"_error": "task terminated by server (410)", "terminated_by_server": True}

    async def _report_messages(msgs) -> bool:
        try:
            _r = await client.report_messages(tid, msgs)
        except Exception:
            return True
        if _r is None:
            log.warning(f"task {tid} report_messages returned None (task terminated?), "
                        f"aborting cloud execution")
            _task_gone.set()
            return False
        return True

    async def _log(stage: str, detail: str = "", journal_detail: str = ""):
        msg = f"[cloud_worker]{_engine_tag} {stage}"
        if detail:
            msg += f": {detail}"
        journal_msg = msg if not journal_detail else f"{msg} ({journal_detail})"
        # journalctl（worker 主机侧）收 journal_detail 版本；任务实时日志（前端展示面）
        # 只收 detail 版本——展示面与排障面分离的载体。journal_detail 进括号补注，
        # 不用冒号拼接（detail 与 journal_detail 同为 key=value 形态时冒号会拼出
        # 「url=proxy: url=<完整>」的双键假象）。
        log.info(journal_msg)
        if _task_gone.is_set():
            return
        await _report_messages([{
            "type": "error" if stage in ("sandbox_fail", "engine_fail", "task_abort") else "log",
            "data": msg,
        }])

    await _log("claim", f"task={tid} repo={task.get('repo_key') or ''} issue={task.get('issue_id') or ''} pool_agent_type={task.get('pool_agent_type', '<MISSING>')}")

    # 1. 获取任务环境变量（含 LLM key + AK/SK）
    # [] env_error（注入环节瞬时异常）有限重试：重试成功则任务继续执行，
    # 不产生 failed；重试耗尽才落到失败路径并保留每轮诊断。
    _env_extra_meta: dict = {}
    task_env, _cred_attempts, _cred_diag = await _get_task_env_with_retry(client, tid, _log, _env_extra_meta)
    _env_extra_included = bool(_env_extra_meta.get("env_extra_included"))
    _env_extra_plain = _env_extra_meta.get("env_extra_plain") or {}

    # [repo-llm-credential spec A 用户裁定] 缺 LLM 凭据 → 不建箱直接 fail（claim 后建箱前
    # 拦截，不浪费 ~43s 沙箱冷启动）——消灭旧"静默跳过→引擎死在半路报晦涩 401"盲区。
    # 真缺凭据（LLM_CRED_MISSING）与 env 组装异常（ENV_ASSEMBLY_*）分流
    # 上报——error_code 随 fail 透传，服务端回填 task_errors / failure_info；用户文案
    # 不变（真缺凭据仍是指引 hint，组装异常仍是平台日志指引）。
    if task_env.get("llm_cred_missing"):
        _hint = task_env.get("llm_cred_hint") or "缺少 LLM 凭据，请在对应设置的 LLM 凭据区配置后重试"
        _err_code = task_env.get("error_code") or ""
        # [] 日志补 task_id 级诊断：注入阶段 + 异常类型 + 尝试次数
        # （保留 llm_cred_missing 前缀与 source/task 字段，仅追加后缀字段）
        _diag = (f"source={task_env.get('llm_cred_source', '')} task={tid} "
                 f"stage={task_env.get('llm_cred_stage', '')} "
                 f"cause={task_env.get('llm_cred_cause', '')} attempts={_cred_attempts}")
        if task_env.get("env_error"):
            await _log("env_assembly_error",
                       f"error_code={_err_code} stage={task_env.get('env_assembly_stage', '')} "
                       f"task={tid} attempts={_cred_attempts}")
        await _log("llm_cred_missing", _diag)
        for _line in _cred_diag:
            await _log("llm_cred_missing", f"attempt-diag {_line}")
        # [LLM 不可用=配置问题，不是任务失败] 缺凭据 / 组装失败都不建箱、不烧 attempts：
        # 写结构化 blocked_reason（配置恢复后下一轮认领自动覆盖），任务回队保持 queued。
        # 回队失败才退回旧的 fail 路径，避免任务悬在 running。
        _mode = "system" if task_env.get("llm_cred_source") == "system" else "user"
        _blocked = ""
        try:
            from src.domains.runtime import public as _rt_public
            _blocked = _rt_public.mark_task_llm_blocked(
                tid, reason=str(_err_code or "no_user_credential").lower() or "no_user_credential",
                message=_hint, hint=_hint,
                source=str(task_env.get("llm_cred_source") or ""),
                engine_type=str(task.get("engine_type") or task.get("engine") or ""),
                mode=_mode)
        except Exception as _be:  # noqa: BLE001 - 标记失败不改变回队结论
            log.warning(f"llm_cred_missing: mark blocked failed task={tid}: {_be}")
        _rq_ok = False
        try:
            _rq = await client.requeue(tid, force=True,
                                       run_token=str(task.get("started_at") or ""),
                                       queue_wait="llm_not_configured")
            _rq_ok = isinstance(_rq, dict) and bool(_rq.get("recycled"))
        except Exception as _re:  # noqa: BLE001
            log.warning(f"llm_cred_missing: requeue error task={tid}: {_re}")
        if _rq_ok:
            await _log("llm_gate", f"queued reason={_err_code or 'no_user_credential'} "
                                   f"blocked={_blocked or 'failed'}")
            return {"_error": _hint, "_skip_terminal": True, "_requeued": True,
                    "_infra": True, "sandbox_id": ""}
        try:
            await client.fail(tid, _hint, error_code=_err_code)
        except Exception as _fe:
            log.warning(f"llm_cred_missing: report fail error: {_fe}")
        return {"_error": _hint}

    env = {}
    env["DEVOPS_EVENT_TYPE"] = task.get("event_type") or ""
    env["REPO_FULL_NAME"] = task.get("repo_key") or ""
    # [broker 防御层标记必须转发] 服务端 broker=on 的声明只经 /env 的 task_env 下发；
    # 本函数是白名单式组 env，不转发就等于防御层判据恒空（"worker 只是防御层"
    # 变成死代码，篡改 worker / 下发链断裂时不会 fail-closed）。标记按布尔语义解析，
    # 只有真值才转发并归一为 "1"，"0"/"false" 不得被当成开启。
    if _broker_env_flag_on(task_env.get("GRAPE_LLM_BROKER_ENABLED")):
        env["GRAPE_LLM_BROKER_ENABLED"] = "1"
    _is_chat = (task.get("event_type") or "") == "chat" or (task.get("agent_type") or "") == "chat"
    if _is_chat:
        if task_env.get("USER_GITCODE_TOKEN"):
            env["USER_GITCODE_TOKEN"] = task_env["USER_GITCODE_TOKEN"]
    else:
        # devops 事件任务：按平台派生 bot token 键（BOT_GITCODE_TOKEN / BOT_GITEE_TOKEN …），
        # 不注入 USER_*_TOKEN。过去写死 gitcode 键 → gitee 仓库在沙箱侧 token 恒空 → 不 clone。
        _bot_tok = task.get("repo_gitcode_token") or ""
        _bot_key = "BOT_GITCODE_TOKEN"
        try:
            from src.domains.runtime.vcs.clone_endpoint import bot_token_env_name

            _bot_key = bot_token_env_name(task.get("repo_key") or "")
        except Exception as _be:
            log.warning(f"bot token env name derive failed: {_be}")
        if not _bot_tok:
            # P2：无凭据运行必须可见（此前静默空值 → 沙箱 askpass 回声为空 →
            # 推送 401 被误判成"token 失效/权限不足"，实测排查两轮）
            log.warning(
                f"cloud_worker: 任务 {task.get('id') or task.get('tid') or '-'} 无可用的"
                f"仓库 bot 凭据（repo_key={task.get('repo_key') or '-'}，键={_bot_key}）"
                f"——沙箱内 git push/PR 将不可用，请检查派发侧凭据注入")
        env[_bot_key] = _bot_tok
        if _bot_key != "BOT_GITCODE_TOKEN":
            # 升级期兜底：旧引擎 / bwrap 白名单仍按 gitcode 键名读
            env.setdefault("BOT_GITCODE_TOKEN", _bot_tok)

    _claim_env_extra_error = str(task.get("env_extra_error") or "")
    _env_extra = task.get("env_extra") or ""
    _snapshot_ok = True
    _snapshot_status = ""
    from src.domains.runtime.engine.env_extra_security import use_api_env_snapshot
    _api_snap, _use_api_snap = use_api_env_snapshot(_env_extra_included, _env_extra_plain)
    if _use_api_snap:
        # 新服务端已在 /env 里给出明文 env 快照（空 dict 也是合法快照）：worker 不再本地解。
        env = _merge_snapshot_env(env, _api_snap)
        task["env_extra"] = dict(_api_snap)
        task.pop("env_extra_error", None)  # /env 已给可用快照，claim 期错误不再适用
    elif _claim_env_extra_error and not _env_extra:
        # claim 出口已把不可解的信封压成 env_extra={}：拿空值本地解密会被判成合法
        # 空快照，跳过显式失败守卫，所以这里直接按 claim 失败处理。
        _snapshot_ok = False
        _snapshot_status = f"claim:{_claim_env_extra_error}"
    elif _env_extra:
        try:
            from src.domains.runtime.engine.env_extra_security import resolve_env_extra_snapshot
            _local_env, _snapshot_ok, _snapshot_status = resolve_env_extra_snapshot(
                _env_extra, task_id=str(task.get("id") or ""), credential_id=task.get("credential_id"))
            if _snapshot_ok:
                env = _merge_snapshot_env(env, _local_env)
        except Exception as _se:
            _snapshot_ok = False
            _snapshot_status = f"resolve_error:{type(_se).__name__}"
    if (_env_extra or _claim_env_extra_error) and not _snapshot_ok:
        _why = (f"claim 出口解密失败（env_extra_error={_claim_env_extra_error}）"
                if _claim_env_extra_error else "本地解密失败")
        _snap_msg = (f"任务 env 无法获取：/env 未返回可用的 env_extra_plain，且{_why}"
                     f"（status={_snapshot_status or 'unknown'}）。"
                     f"请升级服务端到返回 env_extra_plain 的版本，或检查 claim/worker 侧凭据密钥"
                     f"（credential_keys）；task={tid}")
        await _log("env_snapshot_unavailable", _snap_msg)
        try:
            await client.fail(tid, _snap_msg, error_code="ENV_SNAPSHOT_UNAVAILABLE")
        except Exception:
            pass
        return {"_error": _snap_msg}

    # 快照/派发 env 里的 REPO_FULL_NAME 可能是账号名/纯属主名，注入前
    # 拒绝该值并登记指标：按 repo_key 派生合法全名，repo_key 也派不出时落空串
    # （拒绝注入），沙箱命令不再拿到非法 owner。
    try:
        _sanitize_env_repo_full_name(env, task.get("repo_key") or "")
    except Exception as _rke:
        log.warning(f"cloud_worker: repo identity sanitize skipped: {_rke}")

    # 云沙箱无仓库 worktree，PR 订阅 QA 门禁不可复跑——显式降级。
    _head_sha_5398 = _degrade_delivery_head_check_for_no_worktree(task, env)
    if _head_sha_5398 is not None:
        await _log("delivery_head_check",
                   _delivery_head_check_degrade_line(_head_sha_5398))

    # LLM 凭据从 /env API 取
    if task_env.get("_LLM_API_KEY"):
        # [全局 CloudWorker 硬约束] global scope 只允许系统凭据；即使服务端
        # 组装异常把 user/repo key 带进来，worker 侧也拒绝执行，不把用户
        # appkey 送进全局沙箱。source 由 _assemble_llm_credentials 写入。
        if _is_global_llm_source_violation(task_env):
            _msg = "全局 CloudWorker 只允许使用系统 LLM 凭据，已拒绝非 system 来源的 key"
            await _log("llm_cred_violation",
                       f"scope=global source={task_env.get('llm_cred_source', '')} task={tid}")
            try:
                await client.fail(tid, _msg, error_code="LLM_GLOBAL_CRED_VIOLATION")
            except Exception as _fe:
                log.warning(f"global llm guard: report fail error: {_fe}")
            return {"_error": _msg}
        env["_LLM_PROVIDER"] = task_env.get("_LLM_PROVIDER", "")
        env["_LLM_API_KEY"] = task_env.get("_LLM_API_KEY", "")
        env["_LLM_BASE_URL"] = task_env.get("_LLM_BASE_URL", "")
        env["_LLM_MODEL"] = task_env.get("_LLM_MODEL", "")

    if task.get("skill_obs_url"):
        env["SKILL_OBS_URL"] = task["skill_obs_url"]

    # GRAPE_SERVER_URL
    # [E-02 沙箱回环修复 2026-11-13] 任务行的 server_url 是建单进程视角的本机地址
    # （127.0.0.1:8081/8083）——对云沙箱无意义（沙箱内的 127.0.0.1 是沙箱自身，
    # 引擎调平台 API 全部 Connection refused，实测 round8 vod 结果）。云沙箱场景
    # 用 worker 自身的主控地址（CLOUD_WORKER_SERVER_URL，nginx 单入口）覆盖。
    # 2026-11-22：worker 自身配置优先——它才是"我确实能连到主控"的实证。
    # 任务行的 server_url 是建单进程视角算出来的（可能是公网/回环），远端 worker
    # 未必可达（实测 .213 到公网 IP 000 不可达 → grape CLI 全 301）。

    # [双地址拆分 12-03] worker 与云沙箱对主控的可达地址可能不同：worker 在主控
    # 同机（走内网/EIP 无 hairpin 实测 000）而沙箱在华为云（只能走公网 EIP）——
    # 单一 CLOUD_WORKER_SERVER_URL 顾一头断另一头（devbox-real efa7f235 全链
    # 超时假在线的根因）。CLOUD_WORKER_SANDBOX_SERVER_URL 专管"注入沙箱的回连
    # 地址"，优先级最高；缺省回落原行为零影响。
    _cw_server = (os.environ.get("CLOUD_WORKER_SERVER_URL", "")
                  or os.environ.get("RUNTIME_SERVER_URL", ""))
    _cw_sandbox_server = os.environ.get("CLOUD_WORKER_SANDBOX_SERVER_URL", "")
    _task_server = task.get("server_url") or ""
    _effective = _cw_sandbox_server or _cw_server or _task_server
    if _effective and _task_server and _effective != _task_server:
        log.info(f"cloud_worker: 回连基址以 worker 配置为准 {_task_server} -> {_effective}")
    # 云沙箱 worker 业务基址缺失 fail-closed——此前仅 `if _effective`
    # 才注入，`_effective` 为空时静默跳过，沙箱内 `grape` CLI 回落 localhost:8000
    # （沙箱自身 → Connection refused）被误判为服务故障。统一走守卫：worker 自身
    # 主控地址 / 任务 server_url 均不可用时显式失败并回报可诊断文案。
    from src.kernel.prompt_builder import (
        ensure_task_business_base_env as _ensure_biz_env,
        is_task_business_base_degraded as _is_biz_degraded,
    )
    # degraded 时不拿 worker 地址回填，确保执行侧真正 fail-closed。
    _svc_ok, _svc_msg = _ensure_biz_env(env, fallback=_effective, where="cloud_worker")
    if not _svc_ok:
        _code = "SERVER_URL_DEGRADED" if _is_biz_degraded(env) else "SERVER_URL_MISSING"
        await _log("server_url_missing", _svc_msg)
        try:
            await client.fail(tid, _svc_msg, error_code=_code)
        except Exception as _fe:
            log.warning(f"server_url_missing: report fail error: {_fe}")
        return {"_error": _svc_msg}

    # 票据形态判定单一权威（token.is_ticket）：rebase 分支与 broker fail-closed
    # 防御分支共用——无条件导入，两分支任一先走都不能 UnboundLocalError。
    from src.domains.runtime.agents.sandbox.token import is_ticket as _is_ticket
    if env.get("_LLM_BASE_URL"):
        from src.domains.runtime.agents.sandbox.llm_broker import rebase_broker_url as _rebase
        if _is_ticket(str(env.get("_LLM_API_KEY") or "")):
            env["_LLM_BASE_URL"] = _rebase(env["_LLM_BASE_URL"], _effective)

    from src.domains.runtime.agents.sandbox.sandbox_context import build_context as _build_ctx
    _ctx = _build_ctx(task)
    _provider_id = _ctx.provider_id
    if _provider_id:
        _max_sandboxes = _provider_configs.get(_provider_id, {}).get("max_sandboxes", 10)
        try:
            _throttle = await client.get_provider_active_sandboxes(_provider_id, task_id=tid)
            _active = _throttle.get("active_count", 0)
            # v3（审查 Optional-1）：预检判定抽成纯函数，便于行为级用例
            # （预检超限 = 排队，不是任务失败；max 脏值/缺失按 10 兜底，不把缺失当恒满）。
            from src.domains.runtime.engine.sandbox_setup_retry import (
                build_metric_line, precheck_effective_max, precheck_should_queue)
            _max = precheck_effective_max(_throttle.get("max_sandboxes", _max_sandboxes))
            if precheck_should_queue(_active, _max):
                await _log("throttle", f"provider_id={_provider_id} active={_active} max={_max}")
                # 竞态修复（PR !2367 E2E 发现）：metric 日志必须在
                # requeue **之前**发。旧序（requeue→_log）下，消息批到达 /messages
                # 路由时任务已是 queued，auto-fix 会把它翻回 running（不写
                # started_at）→ claim 永不重认领 → 永久僵尸（<task_id redacted> 现场）。
                # 先发日志：auto-fix 翻转时任务本就 running（语义无害），requeue
                # 之后 worker 不再对本任务发任何消息。
                # 带 attempt 维度（第几次排队尝试）——「1 个任务被拒 46 次」
                # 与「46 个任务各被拒 1 次」可区分；attempt 由服务端连续 throttle 计数下发。
                from src.domains.runtime.engine.sandbox_queue import (
                    QUEUE_REASON as _QUEUE_REASON, queue_attempt_of as _queue_attempt_of)
                await _log("sandbox_setup_metric", build_metric_line(
                    "sandbox_setup_precheck_queued", "provider_capacity",
                    _ctx.sandbox_provider or "", task_id=tid,
                    attempt=_queue_attempt_of(task)))
                # 容量预检超限 = 排队，不是任务失败。requeue_task 的
                # 活跃度守卫会拒收「刚写过 task_messages」的 running 任务（建箱前
                # claim/sandbox_prepare 日志刚写过），必须 force 才真正回队；不 force
                # 时 recycled=False，任务会悬在 running 直到僵尸回收。
                # queue_wait 标明「排队」语义 → 服务端保留 created_at
                # （FIFO/唤醒序，杜绝后建任务插队）、不写 RECENT_FORCE_REQUEUE、
                # 记连续 throttle 并在 ≥3 次后停放退避。
                _rq = await client.requeue(tid, force=True,
                                          run_token=str(task.get("started_at") or ""),
                                          queue_wait=_QUEUE_REASON)
                _requeued = isinstance(_rq, dict) and bool(_rq.get("recycled"))
                if _requeued:
                    # 已回队：本协程不得再上报 failed（否则守卫拒收后任务同时被标 failed）
                    # 结构化 requeued/infra 标记——worker 已回队，本协程
                    # 不得上报 failed；agent 侧依 _requeued/_infra 短路（_skip_terminal
                    # 保留兼容旧调用方）。
                    return {"_error": "throttled: provider capacity full "
                                      f"(provider_id={_provider_id} active={_active}/{_max})",
                            "_skip_terminal": True, "_requeued": True, "_infra": True,
                            "_sandbox_metric": {"active_count": _active, "max_sandboxes": _max},
                            "sandbox_id": ""}
                log.warning(f"{_engine_tag}precheck requeue rejected "
                            f"(provider_id={_provider_id} active={_active}/{_max}) — "
                            f"continue fail-open: create sandbox and let setup error "
                            f"surface with reason")
        except Exception as _te:
            log.warning(f"throttle check failed for provider_id={_provider_id}: {_te}")

    from src.domains.runtime.engine.worker_services import create_worker_services
    _services = create_worker_services(client=client, is_local=False)  # 吊销用（收尾两路径）
    _broker_enabled_flag = _broker_env_flag_on(env.get("GRAPE_LLM_BROKER_ENABLED"))
    _key_form = (env.get("_LLM_API_KEY") or "")
    if _broker_enabled_flag:
        if _key_form and not _is_ticket(_key_form):
            log.error(f"{_engine_tag}llm broker server flag on but raw key received task={tid} "
                      "— worker side defense: refuse to build sandbox (fail-closed)")
            return {"_error": "llm broker server flag present but raw LLM key received (fail-closed)",
                    "_skip_terminal": False,  # uid-guard: allow 既有 fail-closed 返回结构键，非持久化 payload
                    "sandbox_id": ""}  # uid-guard: allow 同上——与同函数其他 _error 分支同形态

    # LLM 通道形态进任务实时日志（排障：报错时一眼知道打的是哪扇门）。
    # 实时日志是前端展示面，只报形态占位（url=proxy / url=direct）；完整 t1 中转 URL
    # 只进 worker 主机 journalctl（journal_detail）——它是排障唯一完整来源。
    # 判据用换票标记（与票格式版本解耦）：标记在 ⇒ _LLM_BASE_URL 必是 t1 中转
    # URL（无秘密——不含真实上游/票据/key）；标记不在 ⇒ 直连，URL 即真实上游，
    # 两侧都不打、只回 direct 字面量。
    _broker_shape = "proxy" if _broker_enabled_flag else "direct"
    _llm_url = env.get("_LLM_BASE_URL", "") if _broker_enabled_flag else ""
    await _log("llm_broker", f"url={_broker_shape}",
               journal_detail=f"url={_llm_url or 'direct'}")

    _llm_env = {k: v for k, v in env.items() if k.startswith("_LLM_")}
    # [egress 首通修复 2026-11-16] 有效 server URL 透传建箱链——_build_egress_network
    # 第 1 优先级读 _init_envs.GRAPE_SERVER_URL 推断 allow_out，但 prepare() 此前不接收
    # 任务 env → 落到 CLOUD_WORKER_SERVER_URL（127.0.0.1 形态）→ allow_out 指向沙箱自身，
    # 内网 grape API 全拒（event 4 实测：Connection refused 多轮）。与 llm_env 同款通道传入。
    _server_env = {"GRAPE_SERVER_URL": env["GRAPE_SERVER_URL"]} if env.get("GRAPE_SERVER_URL") else None

    _main_loop = asyncio.get_running_loop()

    def _http_state_reporter(*, state, sandbox_id="", issue_id="", repo_key="",
                             provider="", provider_id=0, agent_installed=None,
                             _task_id=None, **_kwargs):
        from src.domains.runtime.agents.sandbox.backends.api import coerce_provider_id
        _obs_gen = 0
        _obs_worker = ""
        try:
            from src.domains.runtime.agents.sandbox.ledger import get_ledger, owner_tag
            _obs_worker = owner_tag()
            _rec = (get_ledger().get(sandbox_id=sandbox_id) if sandbox_id else None) or {}
            _obs_gen = int(_rec.get("generation") or 0)
        except Exception as _le:  # 观测字段缺省：ledger 读失败不阻断状态上报
            log.debug(f"[probe-state] ledger read failed, obs fields default: {_le}")
        try:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is None and _main_loop and not _main_loop.is_closed():
                future = asyncio.run_coroutine_threadsafe(
                    client.report_sandbox_status(
                        tid,
                        issue_id=issue_id,
                        repo_key=repo_key,
                        sandbox_id=sandbox_id,
                        state=state,
                        provider=provider,
                        provider_id=coerce_provider_id(provider_id),
                        agent_installed=agent_installed or 0,
                        generation=_obs_gen, worker_id=_obs_worker,
                        desired_state=state,
                    ),
                    _main_loop,
                )
                def _on_future_done(f):
                    try:
                        _warn_if_report_rejected(f.result(), sandbox_id)
                    except Exception as e:
                        log.warning(f"http_state_reporter (threadsafe) failed: {e}")
                future.add_done_callback(_on_future_done)
                return
            task_obj = loop.create_task(
                client.report_sandbox_status(
                    _task_id or tid,
                    issue_id=issue_id,
                    repo_key=repo_key,
                    sandbox_id=sandbox_id,
                    state=state,
                    provider=provider,
                    provider_id=coerce_provider_id(provider_id),
                    agent_installed=agent_installed or 0,
                    generation=_obs_gen, worker_id=_obs_worker,
                    desired_state=state,
                )
            )
            # P1-4 修复：存储 task 引用防 GC
            _pending_state_reports.add(task_obj)
            task_obj.add_done_callback(_pending_state_reports.discard)
            def _on_done(t):
                if t.exception():
                    log.warning(f"http_state_reporter failed: {t.exception()}")
                else:
                    _warn_if_report_rejected(t.result(), sandbox_id)
            task_obj.add_done_callback(_on_done)
        except Exception as e:
            log.warning(f"http_state_reporter: {e}")

    # 4b. ：clone 用户名派生失败 = 不可克隆 → 建箱前显式失败（fail-closed）。
    # 必须带凭据类稳定码：此前这里在 prepare 线程里抛裸 RuntimeError，上层只能记成
    # 通用 runtime 文本，正是本 issue 要消灭的「认证失败被归因成别的东西」。
    if getattr(_ctx, "clone_identity_error", "") and getattr(_ctx, "repo_url", ""):
        _cu_msg = f"credential_clone_username: {_ctx.clone_identity_error}"
        # 派生账号名时上游 401/403 也是真实使用失败，回流凭据健康
        # （429/5xx/网络异常不写状态）。
        try:
            from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
            from src.domains.mgmt.public import record_repo_credential_failure_any
            _cu_status = extract_http_status_from_exc(RuntimeError(_ctx.clone_identity_error))
            if _cu_status in (401, 403):
                record_repo_credential_failure_any(getattr(_ctx, "repo_key", ""), _cu_status)
        except Exception as _cu_re:  # noqa: BLE001 - 回流失败不改变失败结论
            log.warning(f"clone username credential reflow skipped: {_cu_re}")
        log.error(f"{_engine_tag}clone username unresolved, refusing to create sandbox: "
                  f"{_ctx.clone_identity_error}")
        await _log("clone_username_unresolved", _cu_msg[:400])
        return {"_error": _cu_msg, "_error_code": "credential_username_mismatch",
                "_started": False, "detail": _ctx.clone_identity_error[:400]}

    # 5. 走 prepare()——统一安全策略（不再直接调 provider.create_sandbox）
    _bootstrap_t0 = time.monotonic()  # bootstrap 耗时起点（建箱前）
    from src.domains.runtime.agents.sandbox import sandbox_manager
    _sandbox = None
    try:
        await _log("sandbox_prepare", f"provider={_ctx.sandbox_provider or 'bwrap'} template={_ctx.template_id}")
        # 5. 走 prepare()——统一安全策略（不再直接调 provider.create_sandbox）
        import asyncio as _aio
        def _sync_prepare(_env_override=None):
            _sb = sandbox_manager.prepare(
                exec_backend=engine_name, cwd="", ctx=_ctx,
                state_reporter=_http_state_reporter, llm_env=_llm_env,
                server_env=(_env_override or _server_env),
            )
            # 内聚：从 ctx 设置 repo 信息（__enter__ → _init_sandbox 第 7 步用）
            # 不能在 __enter__ 前调 configure_repo（self._sandbox 还没创建）
            # 派生失败已在 4b 处建箱前 fail-closed（带稳定码），此处不再重复判定。
            # 直接设私有属性，_init_sandbox 第 7 步从这些属性读
            if hasattr(_sb, '_repo_url') and _ctx.repo_url:
                _sb._repo_url = _ctx.repo_url
                _sb._bot_token = _ctx.bot_token
                _sb._work_branch = _ctx.work_branch
                # clone 用户名（basic_password 平台必须是令牌所属账号 login）：
                # 过去只注入 url/token/branch，云沙箱 askpass 回退 "bot" → gitee 必被拒。
                if hasattr(_sb, "_clone_username"):
                    setattr(_sb, "_clone_username", getattr(_ctx, "clone_username", "") or "")
                log.info(f"{_engine_tag}repo info set from ctx: repo_url={_ctx.repo_url[:50]} "
                         f"bot_token={'yes' if _ctx.bot_token else 'no'} "
                         f"clone_user={getattr(_ctx, 'clone_username', '') or '-'}")
            else:
                log.warning(f"{_engine_tag}repo info NOT set: hasattr_repo_url={hasattr(_sb, '_repo_url')} ctx_repo_url={_ctx.repo_url[:50] if _ctx.repo_url else '(empty)'}")
            _sb.__enter__()
            return _sb
        # [候选与探针 A+B 2026-12-07] 沙箱回连地址因部署形态而异：SaaS DevBox 只能到
        # 公网、自部署 DevBox/cubesandbox 在内网、worker 自己往往到不了自己的 EIP。
        # 候选按序建箱+试连，第一个 2xx 的胜出并缓存；失败换下一个（默认最多 2 次）。
        #五源⑤ <undecided: 需要「建箱成本 × 候选命中率」实测（候选数/命中分布）>，
        #现回落 2 = 常见双候选（内网/公网）各试一次，env 可覆盖，实测定值后回填。
        _srv_cands = _sandbox_server_candidates(_ctx.provider_id, task)
        _try_limit = max(1, min(len(_srv_cands) or 1,
                                _env_int("CLOUD_WORKER_SANDBOX_SERVER_TRY", 2)))
        _winner = ""
        _probe_msg = ""
        _probe_url = ""
        for _ci, _cand in enumerate((_srv_cands or [""])[:_try_limit]):
            _env_try = {"GRAPE_SERVER_URL": _cand} if _cand else _server_env
            if _ci:
                await _log("sandbox_retry", f"candidate={_ci}:{_cand or '(none)'}")
            _sandbox = await _aio.to_thread(_sync_prepare, _env_try)
            await _log("sandbox_created",
                       f"sandbox_id={getattr(_sandbox, 'sandbox_id', '') or ''} candidate={_ci}")
            if not _env_try:
                break
            _probe_ok, _probe_msg, _probe_url = await _probe_sandbox_egress(_sandbox, _env_try)
            if _probe_ok:
                _winner = _cand
                break
            await _log("egress_blocked",
                       f"candidate={_ci}:{_cand} probe={_probe_url} detail={_probe_msg[:200]}")
            log.error(f"{_engine_tag}egress reachability check FAILED (candidate {_ci}): {_probe_msg}")
            _egress_sid = getattr(_sandbox, '_sandbox_id', '') or ''
            try:
                await _aio.to_thread(_sandbox.kill)
            except Exception as _ke:
                log.warning(f"{_engine_tag}egress_blocked kill failed: {_ke}")
            if _egress_sid:
                try:
                    # shield：任务超时/进程收尾也要把上报送达（W7/C1）
                    await asyncio.shield(client.report_sandbox_status(
                        tid,
                        issue_id=task.get("issue_id", ""),
                        repo_key=task.get("repo_key", ""),
                        sandbox_id=_egress_sid,
                        state="killed",
                        provider=_ctx.sandbox_provider or "",
                        provider_id=_ctx.provider_id or 0,
                        error=f"egress_blocked: {_probe_msg}"[:200],
                    ))
                except (Exception, asyncio.CancelledError) as _re:
                    log.warning(f"{_engine_tag}egress_blocked state report failed: {_re}")
            if _ci + 1 >= _try_limit:
                return {"_error": "egress_blocked", "detail": _probe_msg,
                        "sandbox_id": _egress_sid}
            _sandbox = None
        if _winner:
            _write_sandbox_server_cache(_ctx.provider_id, _winner)
            # [沙箱回连地址归一 2026-12-07/12-09] 胜者回流：任务 env 中回环/RFC1918 值的
            # 五把回连基址（三面基址 + GRAPE_SERVER_URL/RUNTIME_SERVER_URL）归一为
            # _winner（公网域名/显式合法值不动）——proc_env 后续进
            # dispatch_execution（含 ACP 路径 proc_env 后到后赢的覆盖），在此归一即
            # 同步堵住执行层合并把 worker 内网改写值带回沙箱的口子。
            _normalize_service_base_env_to_winner(env, _winner)
        _sandbox_id = getattr(_sandbox, '_sandbox_id', '') or ''
        if _sandbox_id:
            try:
                await client.report_sandbox_status(
                    tid,
                    issue_id=task.get("issue_id", ""),
                    repo_key=task.get("repo_key", ""),
                    sandbox_id=_sandbox_id,
                    state="running",
                    provider=_ctx.sandbox_provider or "",
                    agent_installed=1,
                    template_id=_ctx.template_id or "",
                    template_name=_ri_template_name(task),
                    engine_type=_ctx.engine_type or "",
                    provider_id=_ctx.provider_id or 0,
                )
            except Exception as _se:
                log.warning(f"{_engine_tag}state report running failed: {_se}")

    except Exception as e:
        # 建箱异常按 reason 分流（no_more_resource / quota_exceeded 可重试；
        # user_config / other 不可重试）。分类只在本层做一次，失败文案带机器可读
        # `[reason=...]` 后交给服务端终态钩子（service.fail_task →
        # sandbox_setup_retry.handle_task_failure）决定退避回队或判死——worker 不自持
        # 重试循环，也不占 worker 并发。
        from src.domains.runtime.engine.sandbox_setup_retry import (
            METRIC_LOG_TAG, REASON_PROVIDER_TEMPLATE, build_metric_line,
            classify_setup_error, format_setup_error, max_retries, retries_used,
        )
        _cls = classify_setup_error(e)
        _setup_reason = _cls["reason"]
        _retryable = bool(_cls["retryable"])
        _attempts_used = retries_used(task)
        _exhausted = _retryable and _attempts_used >= max_retries()
        _err_text = format_setup_error(e, _setup_reason, retry_exhausted=_exhausted)
        log.error(f"{_engine_tag}sandbox setup failed: {e} "
                  f"(reason={_setup_reason}, retryable={_retryable}, "
                  f"attempt={_attempts_used + 1}/{max_retries() + 1})")
        await _log("sandbox_fail", f"err={e} reason={_setup_reason} retryable={_retryable}")
        await _log("sandbox_setup_metric", build_metric_line(
            "sandbox_setup_failed", _setup_reason, _ctx.sandbox_provider or "",
            attempt=_attempts_used + 1, task_id=tid))
        log.info(f"{METRIC_LOG_TAG} sandbox_setup_failed{{reason={_setup_reason},"
                 f"provider={_ctx.sandbox_provider or ''},attempt={_attempts_used + 1}}} task={tid}")
        _fail_sandbox_id = getattr(_sandbox, '_sandbox_id', '') or '' if _sandbox else ''
        if _fail_sandbox_id:
            try:
                await asyncio.to_thread(_sandbox.kill)
            except Exception:
                pass
            try:
                await asyncio.shield(client.report_sandbox_status(
                    tid,
                    issue_id=task.get("issue_id", ""),
                    repo_key=task.get("repo_key", ""),
                    sandbox_id=_fail_sandbox_id,
                    state="killed",
                    provider=_ctx.sandbox_provider or "",
                ))
            except (Exception, asyncio.CancelledError):
                pass
        # [沙箱迁移] setup_failed 行：沙箱列表页可见失败原因——有真实 sandbox_id 用之
        # （kill 后行已存在，此处覆盖 state+error）；无（建箱即失败）用虚拟 id
        # setup-{task_id} 让列表留痕。模板/引擎取任务上下文快照。
        # provider 模板/绑定未就绪属于「本就不该被调度到这个 provider」，
        # 不是建箱失败副本——不落 setup_failed 台账行（否则次 provider 的失效配置
        # 会在列表里留下假失败，掩盖真实调度缺陷）。
        if _setup_reason != REASON_PROVIDER_TEMPLATE:
            try:
                await asyncio.shield(client.report_sandbox_status(
                    tid,
                    issue_id=task.get("issue_id", ""),
                    repo_key=task.get("repo_key", ""),
                    sandbox_id=_fail_sandbox_id or f"setup-{tid}",
                    state="setup_failed",
                    provider=_ctx.sandbox_provider or "",
                    agent_installed=0,
                    template_id=_ctx.template_id or "",
                    template_name=_ri_template_name(task),
                    engine_type=_ctx.engine_type or "",
                    provider_id=_ctx.provider_id or 0,
                    error=_err_text,
                ))
            except (Exception, asyncio.CancelledError):
                pass
        try:
            await _services.revoke_proxy_token(tid)
        except Exception:
            pass
        return {"_error": _err_text, "_setup_reason": _setup_reason, "_retryable": _retryable}

    _result = None
    await _log("exec_start", f"engine={engine_name}")
    # 心跳线程：agent 执行期间定期上报 progress 到 task_messages，防止 reap 误判卡死
    # 通用能力——所有云沙箱引擎（hermes/opencode/codearts）在 LLM 调用或工具执行期间
    # 可能长时间无事件产出，但任务仍在正常执行。心跳让 reap 活跃度检查能看到任务活着。
    _heartbeat_stop = asyncio.Event()
    _task_cancelled = asyncio.Event()

    async def _heartbeat_loop():
        from src.domains.runtime.engine.client import TASK_NOT_FOUND
        while not _heartbeat_stop.is_set():
            try:
                await asyncio.wait_for(_heartbeat_stop.wait(), timeout=120)
            except asyncio.TimeoutError:
                pass
            if _heartbeat_stop.is_set():
                break
            try:
                await client.report_progress(tid, summary=f"[heartbeat] engine={engine_name} executing")
            except Exception:
                pass
            try:
                _state = await client.get_task_state(tid)
                # cancelled = 用户终止；not_found = 任务已不存在/已被别的 runtime 接管
                # （get_task_state 已把任务级 404 映射成 TASK_NOT_FOUND）。两者都必须
                # 中断执行 → finally 杀沙箱，否则沙箱空转烧钱且回报全被 404 拒绝。
                if _state in ("cancelled", TASK_NOT_FOUND):
                    log.warning(f"{_engine_tag}task {_state} on server, breaking execution loop (state={_state})")
                    _task_cancelled.set()
                    _heartbeat_stop.set()
                    break
            except Exception:
                pass

    _heartbeat_task = asyncio.create_task(_heartbeat_loop())

    # ── 用量采集上报（）──
    # 云沙箱执行链此前完全不消费 usage 事件：引擎产出被静默丢弃 → obs_llm_usage 0 行、
    # 事件详情 engine_model 恒空。这里与 worker/direct 同口径采集：**实时逐轮上报为主**
    # （远端短命——取消/超时/SIGKILL/沙箱 kill 之后收尾批量必丢），终态 drain 兜底。
    _usage_reporter: "_CloudUsageReporter | None" = None
    _usage_session_id = task.get("runtime_session_id") or ""

    async def _drain_usage():
        if _usage_reporter is None:
            return
        try:
            await _usage_reporter.export_ledgers(_sandbox)
        except Exception as _xe:
            log.warning(f"{_engine_tag}usage ledger export failed: {_xe}")
        try:
            await _usage_reporter.drain(session_id=_usage_session_id)
        except Exception as _de:
            log.warning(f"{_engine_tag}usage drain failed: {_de}")

    try:
        prompt = task.get("prompt") or ""
        cwd = task.get("cwd") or ""
        session_id = task.get("runtime_session_id") or ""

        # F1：云沙箱物化/执行与端侧同口径——开跑前核对沙箱内 grape CLI。
        # 缺 CLI 时技能命令必然失败，直接在启动入口失败并给出可读原因（不静默空跑）。
        _cli = await asyncio.to_thread(probe_sandbox_cli, _sandbox)
        if _cli.get("status") == "missing":
            _cli_msg = (
                "runtime CLI 'grape' not found in cloud sandbox "
                f"(agent={task.get('agent_type') or '-'}); every command in the bound "
                "skill runs through it, so the task cannot start. Install the worker CLI "
                "in the sandbox image or put `grape` on PATH, then re-claim the task "
                "(Issue #7052).")
            await _log("cli_dependency_missing", _cli_msg)
            return {"_error": _cli_msg}
        if _cli.get("status") == "stale":
            log.warning(
                f"{_engine_tag}runtime CLI in sandbox {_cli.get('version') or 'unknown'} "
                f"below intercept floor {_cli.get('floor') or '?'} (task={tid}): "
                f"{_cli.get('detail') or ''}")
        elif _cli.get("status") == "unknown":
            log.warning(f"{_engine_tag}runtime CLI probe unavailable or version unverifiable "
                        f"in sandbox (task={tid}): {_cli.get('detail') or 'no run_cmd'}")
        elif _cli.get("version"):
            log.info(f"{_engine_tag}runtime CLI in sandbox: {_cli.get('binary')} "
                     f"{_cli.get('version')} (task={tid})")

        from src.domains.runtime.agents.materializer import DefaultMaterializer, CloudSandboxSink, SkillMaterializeError
        _sink = CloudSandboxSink(_sandbox)
        _materializer = DefaultMaterializer(
            sink=_sink,
            env=env,
            progress=_log,
            client=client,
            tid=tid,
            log_tag=_engine_tag,
        )
        try:
            prompt = await _materializer.materialize(task, prompt)
        except SkillMaterializeError as e:
            await _log("skill_fail", f"err={e}")
            return {"_error": f"skill materialize failed: {e}"}
        finally:
            # AC4：bootstrap 耗时结构化日志（建箱 → repo/资产就绪）。
            # 挂在 finally 上——物化失败样本同样带 bootstrap_ms（复审 F4）；
            # 探针缺席（DevBox/bwrap/NullSandbox 无 _is_repo_cloned）记 unknown，
            # 不再把「无法探测」写成「空目录可直接 clone」的伪事实。
            _repo_state = await _cloud_repo_state(_sandbox)
            try:
                await _log("bootstrap", _bootstrap_log_detail(
                    elapsed_ms=(time.monotonic() - _bootstrap_t0) * 1000,
                    repo_state=_repo_state,
                    repo_dir=getattr(_sandbox, "repo_dir", "") or "",
                    asset_root=getattr(_sandbox, "asset_dir", "") or "",
                ))
            except Exception as _ble:  # noqa: BLE001
                log.warning(f"{_engine_tag}bootstrap log failed: {_ble}")

        # [看门狗 2026-11-12] 差异化静默超时注入——cloud_worker 走独立执行路径
        # (_cloud_execute_task)，agent.py _execute_task_impl 的注入块不经过这里，
        # 云沙箱任务此前恒为默认 300s（实测 vod <task_id redacted>：executor 已接线
        # tool_idle_timeout=_silent_timeout_for(proc_env)，但 env 无值 → 301s 被杀）。
        # 口径与 agent.py 完全一致：按 agent_type setdefault，手动调参不覆盖。
        # 超时/心跳策略单一来源注入（与 agent.py 同口径，scheduler 同源）。
        # 先解析再注入，档位倍率真实驱动云沙箱静默窗口与任务超时；env_extra 显式值优先。
        _policy = None
        try:
            from src.domains.runtime.engine import timeout_policy as _tp
            # （QA 复审 S1/S2）：注入逻辑由 timeout_policy 单一实现，
            # 以 os.environ 为底叠加任务 env 解析，与看门狗 / executor 同源。
            _policy = _tp.apply_policy_env(env, task=task)
        except Exception:
            _policy = None
        if _policy is None:
            try:
                from src.domains.runtime.engine.agent import _AGENT_SILENT_TIMEOUTS
                _cw_silent = _AGENT_SILENT_TIMEOUTS.get((task.get("agent_type") or "").lower())
                if _cw_silent:
                    env.setdefault("AGENT_SILENT_WINDOW", str(_cw_silent))
                    env.setdefault("HERMES_SILENT_TIMEOUT", str(_cw_silent))
            except Exception:
                pass

        backend_name = _ctx.engine_type or backend_for_engine(engine_name)
        if not backend_name:
            await _log("fail", f"unknown engine type: engine_type={_ctx.engine_type} engine_name={engine_name}")
            return {"_error": f"unknown engine type: {_ctx.engine_type or engine_name}"}

        try:
            backend = get_backend(backend_name)
        except Exception as e:
            await _log("fail", f"get_backend failed: backend_name={backend_name} err={e}")
            return {"_error": f"unknown backend: {backend_name}"}

        # M-3 修复：max_exec_seconds 不再用 _dispatch_execution 的 600。
        # 优先用档位策略解析值（与 watchdog/scheduler 同源），未解析时回退 env。
        # （QA 复审 Required）：内层硬上限改用 total_budget——外层看门狗
        # 已按进度感知续跑到总预算，内层若仍以基础 task_timeout 作 max_exec_seconds
        # 会在基础预算处提前杀掉长 QA，导致云路径续跑失效；total_budget 与看门狗同源。
        _task_timeout = int(round(_policy["task_timeout"])) if _policy else int(
            os.environ.get("RUNTIME_TASK_TIMEOUT", "3600"))
        _max_exec_seconds = _resolve_max_exec_seconds(_policy, _task_timeout)

        # 用量采集器（与 worker/direct 同口径）：backend 已确定才建——记录的 source
        # 就是引擎名（辅助调用带 :suffix），turn 用采集器单调轮次，服务端据此算稳定
        # dedup_key，重放同键只 UPSERT 不新增。
        _usage_reporter = _CloudUsageReporter(
            client, tid, backend_name, cwd=cwd, session_id=session_id,
            task_model=task_env.get("_LLM_MODEL") or "", warn=_log,
        )
        # 任务级真实模型快照（服务端按引擎 LLM 凭据解析的 _LLM_MODEL）→ 模板注册补
        # 顶层 model → agent_runtimes.model_name，供事件详情「配置回落」归因。
        _remember_engine_model(backend_name, task_env.get("_LLM_MODEL") or "")

        from src.domains.runtime.agents.executor import dispatch_execution_async
        # 云沙箱流式事件同步登记外层看门狗进度（同 agent._execute_task 口径），
        # 否则外层只有 checkpoint 文件兜底、读不到云路径实时进度，会在 silent_window
        # 处把仍在产出的长 QA 误判静默超时。
        from src.domains.runtime.engine.checkpoint import record_activity as _record_activity
        _text_buf = []
        _buf_type = None
        _buf_opened_at = 0.0
        async for evt_type, data in dispatch_execution_async(
            _sandbox, backend, prompt, cwd, env,
            session_id=session_id,
            label=_engine_tag,
            max_exec_seconds=_max_exec_seconds,
        ):
            try:
                _record_activity(tid, phase=str(evt_type or ""))
            except Exception:
                pass
            if _task_cancelled.is_set():
                _result = {"_error": "cancelled", "cancelled": True}
                break
            if _task_gone.is_set():
                _result = dict(_GONE_RESULT)
                break
            # 用量事件消费（）：只认含 token 字段的 dict——aishell 的
            # usage_update 是 "context usage ..." 上下文占用字符串，不是计费 token，
            # 由 `UsageCollector.feed` 的 dict 守卫直接丢弃，不产生台账行。
            if _usage_reporter is not None and evt_type in ("usage", "step_finish"):
                await _usage_reporter.feed_and_report(evt_type, data)
            if evt_type == "done":
                _result = data
                if isinstance(data, dict) and data.get("oc_session_id"):
                    _usage_session_id = data.get("oc_session_id") or _usage_session_id
                if _text_buf:
                    await _report_messages([{"type": _buf_type or "text", "data": "".join(_text_buf)}])
                    _text_buf.clear()
                    _buf_opened_at = 0.0
                await _log("exec_done", f"result_keys={list(data.keys()) if isinstance(data, dict) else type(data).__name__}")
                break
            if evt_type == "error":
                _result = _build_error_frame_result(data)
                if _text_buf:
                    await _report_messages([{"type": _buf_type or "text", "data": "".join(_text_buf)}])
                    _text_buf.clear()
                    _buf_opened_at = 0.0
                if _result.get("_error_frame_empty"):
                    _inc_error_frame_empty(
                        backend_name or engine_name, _result.get("_error_code"))
                    await _log(
                        "exec_error_empty",
                        f"raw_type={type(data).__name__} raw={_result.get('_raw_frame')} "
                        f"sandbox_id={getattr(_sandbox, '_sandbox_id', '') or ''} "
                        f"task={tid} error_code={_result.get('_error_code')}")
                else:
                    await _log("exec_error", f"err={_result.get('_error')}")
                break
            # report progress messages
            # text/reasoning 事件合并：ACP 流式输出会将一条消息拆成多个 chunk，合并后上报避免前端展示错位
            # step_finish 不触发 flush——ACP 在 stopReason=end_turn 时先发 step_finish 再发剩余 text，
            # 如果 flush 会把同一条 text 拆成两段
            if evt_type in ("text", "reasoning"):
                if _buf_type and _buf_type != evt_type:
                    if not await _report_messages([{"type": _buf_type, "data": "".join(_text_buf)}]):
                        _result = dict(_GONE_RESULT)
                        break
                    _text_buf.clear()
                    _buf_opened_at = 0.0
                if not _text_buf:
                    _buf_opened_at = time.monotonic()
                _buf_type = evt_type
                _text_buf.append(data)
                # 合并窗口到点即落盘：本段输出必须进 task_messages，否则判据侧看不到
                # 任何进展（见 `_LOG_MERGE_WINDOW_SECONDS`）。
                if _merged_buffer_due(_buf_opened_at, time.monotonic()):
                    if not await _report_messages([{"type": _buf_type, "data": "".join(_text_buf)}]):
                        _result = dict(_GONE_RESULT)
                        break
                    _text_buf.clear()
                    _buf_opened_at = 0.0
                continue
            if evt_type == "step_finish":
                if not await _report_messages([{"type": evt_type, "data": data}]):
                    _result = dict(_GONE_RESULT)
                    break
                continue
            if _text_buf:
                _merged = "".join(_text_buf)
                _flush_type = _buf_type or "text"
                _text_buf.clear()
                _buf_type = None
                _buf_opened_at = 0.0
                if not await _report_messages([{"type": _flush_type, "data": _merged}]):
                    _result = dict(_GONE_RESULT)
                    break
            _fwd_msg = _forward_event_message(evt_type, data)
            if _fwd_msg is not None:
                if not await _report_messages([_fwd_msg]):
                    _result = dict(_GONE_RESULT)
                    break

    except Exception as e:
        log.error(f"{_engine_tag}execution failed: {e}")
        await _log("exec_fail", f"err={e}")
        _result = {"_error": str(e)}
    finally:
        import asyncio as _aio
        # 停止心跳线程
        _heartbeat_stop.set()
        _heartbeat_task.cancel()
        try:
            await _aio.wait_for(_heartbeat_task, timeout=3)
        except (Exception, _aio.CancelledError, _aio.TimeoutError):
            pass
        _exc_info = sys.exc_info()
        # 用量终态 drain（）：必须排在 _sandbox.kill() **之前**——账本型
        # 引擎（aishell-dsh/hwcloud）的账本只在沙箱内，杀箱后 read_file_bytes 不可达。
        # 完成/取消/超时/异常四条路径都会走到这里；实时上报已覆盖绝大多数轮次，本步
        # 只补未发出的记录（服务端 dedup_key 同键 UPSERT 幂等，重放不翻倍）。
        # 观测数据不影响任务终态：任何失败只记日志；shield 使 drain 在外部取消下
        # 仍有一次执行机会，超时兜底防止远端 API 卡死拖住清理。
        # 超时 60s <undecided: 需大账本 usage 导出耗时分布测量定上限>
        try:
            await _aio.wait_for(_aio.shield(_drain_usage()), timeout=60)
        except (Exception, _aio.CancelledError, _aio.TimeoutError):
            pass
        if _sandbox is not None:
            _sandbox_id_to_kill = getattr(_sandbox, '_sandbox_id', '') or ''
            if _sandbox_id_to_kill:
                _kill_ok = False
                for _kill_attempt in range(3):
                    try:
                        # P1-8 修复：kill() 是 sync SDK HTTP，包入 to_thread 避免阻塞事件循环。
                        # False 是后端明确报告的失败（不是异常），必须与异常同路重试；
                        # 否则任务已 completed、台账却记 killed，残留箱不再进收割待办。
                        _kill_ret = await _aio.to_thread(_sandbox.kill)
                        if _kill_ret is False:
                            raise RuntimeError("sandbox kill returned False")
                        _kill_ok = True
                        log.info(f"{_engine_tag}sandbox killed: {_sandbox_id_to_kill} attempt={_kill_attempt+1}")
                        break
                    except Exception as _ke:
                        _ke_str = str(_ke).lower()
                        if "not found" in _ke_str or "404" in _ke_str or "does not exist" in _ke_str:
                            _kill_ok = True
                            log.info(f"{_engine_tag}sandbox already gone: {_sandbox_id_to_kill}")
                            break
                        log.warning(f"{_engine_tag}sandbox kill attempt={_kill_attempt+1} failed: {_ke}")
                        try:
                            import asyncio as _aio
                            await _aio.shield(_aio.sleep(2 ** _kill_attempt))
                        except (Exception, _aio.CancelledError):
                            break
                if not _kill_ok:
                    # [W4] 此前这里只打一行 "leaving to idle reaper"——而那个
                    # reaper 根本不存在，箱子就此变成无主残留（现网残留主因之一）。现改为
                    # **交给收割线程**：账本行置 kill_failed（留在 OPEN_STATES 待办里，下轮
                    # 60s 继续重试），并向服务端留痕，不再静默放手。
                    log.error(f"{_engine_tag}sandbox kill failed 3x, handing over to sweep loop: "
                              f"{_sandbox_id_to_kill}")
                    try:
                        from src.domains.runtime.agents.sandbox.ledger import get_ledger
                        _lg = get_ledger()
                        if _lg is not None:
                            _lg.bump_kill_attempts(
                                _sandbox_id_to_kill,
                                "worker kill failed 3x (handed to sweep loop)")
                    except Exception as _lge:
                        log.warning(f"{_engine_tag}ledger handover failed: {_lge}")
                    try:
                        await _aio.shield(client.report_sandbox_status(
                            tid,
                            issue_id=task.get("issue_id", ""),
                            repo_key=task.get("repo_key", ""),
                            sandbox_id=_sandbox_id_to_kill,
                            state="kill_failed",
                            provider=_ctx.sandbox_provider or "",
                            provider_id=_ctx.provider_id or 0,
                            error="kill failed 3x, handed to sweep loop",
                        ))
                    except (Exception, _aio.CancelledError):
                        pass
                else:
                    # [W4] 账本行同步结案（killed 离开待办，收割线程不再管它）
                    try:
                        from src.domains.runtime.agents.sandbox.ledger import get_ledger
                        _lg_ok = get_ledger()
                        if _lg_ok is not None:
                            _lg_ok.set_state(_sandbox_id_to_kill, "killed")
                    except Exception:  # noqa: BLE001 - 记账失败不影响上报
                        pass
                    try:
                        await _aio.shield(client.report_sandbox_status(
                            tid,
                            issue_id=task.get("issue_id", ""),
                            repo_key=task.get("repo_key", ""),
                            sandbox_id=_sandbox_id_to_kill,
                            state="killed",
                            provider=_ctx.sandbox_provider or "",
                        ))
                    except (Exception, _aio.CancelledError):
                        pass
            else:
                try:
                    # P1-8 修复：统一用 to_thread（bwrap kill 虽是空操作，保持一致性）
                    await _aio.to_thread(_sandbox.kill)
                except Exception as e:
                    log.warning(f"{_engine_tag}sandbox kill failed: {e}")
            # 2. __exit__（关 SDK 连接 / cleanup NetworkProxy，幂等）
            try:
                # P2-13 修复：__exit__ -> cleanup() -> SDK close() 是 sync HTTP，包入 to_thread
                await _aio.to_thread(_sandbox.__exit__, *_exc_info)
            except Exception as e:
                log.warning(f"{_engine_tag}sandbox __exit__ failed: {e}")
        try:
            await _aio.shield(_services.revoke_proxy_token(tid))
        except (Exception, _aio.CancelledError):
            pass

    # 上报最终状态（complete/fail）
    # 判定收敛为「收到 error 帧即失败」，不再仅凭 _error 真值，
    # 防止空载荷 error 帧被误判为正常完成（complete）。
    if _result_is_error(_result):
        await _log("fail", f"error={_result.get('_error') or _result.get('_raw_frame')}")
    else:
        await _log("complete", f"task={tid}")

    _sandbox_id_used = getattr(_sandbox, '_sandbox_id', '') or '' if _sandbox else ''
    if _result and isinstance(_result, dict):
        _result["sandbox_id"] = _sandbox_id_used
    else:
        _result = {"_error": "no done event", "sandbox_id": _sandbox_id_used}
    # 上游 LLM 错误帧防线：403/配额/鉴权被引擎当普通文本输出时，不能记成成功。
    try:
        from src.domains.runtime.engine.llm_error_frame import apply_upstream_llm_error
        _result = apply_upstream_llm_error(_result)
    except Exception as _ufe:  # noqa: BLE001 - 防线失败不改变既有结果
        log.warning(f"{_engine_tag}llm error-frame detect failed task={tid}: {_ufe}")
    return merge_skill_materialize_status(_result, task)


def merge_skill_materialize_status(result, task):
    """把技能物化降级事实并入云沙箱回传结果。

    ``SkillMaterializer.materialize`` 只把降级写进入参 task dict（direct/worker 端
    ``evt["_skill_materialize"]`` 是同一契约），而 CloudSandboxSink 这条路径的结果是
    done 帧载荷 ``_result``——不回传，平台侧在会话结束后就答不出「本次执行技能是否
    降级」。字段名与 scheduler 直发端的 ``skill_materialize_status`` 同名，读侧同一口径。
    """
    if not isinstance(result, dict):
        return result
    _mat = (task or {}).get("_skill_materialize") if isinstance(task, dict) else None
    if not isinstance(_mat, dict) or not _mat.get("status"):
        return result
    result.setdefault("skill_materialize_status", str(_mat.get("status") or ""))
    result.setdefault("skill_materialize", _mat)
    return result


async def _refresh_templates(client, config, runtime_ids=None):
    from src.domains.runtime.engine.client import CredentialRevokedError as _CRE
    try:
        templates = await client.get_templates()
        if not templates:
            # [云 worker 领取修复] 空结果必须区分两种语义，调用方据此决定要不要覆盖
            # 已注册清单（此前一律返回 []，一次 499/超时就把 _installed_live 清空 →
            # 下一轮 register([]) → runtime_ids 归零 → 永不 claim）：
            # [] = 平台确实没有模板（真空）→ 返回空清单，允许同步清空
            # None/其他 = 拉取失败/未知 → 返回 None 哨兵，沿用上一份快照
            if templates is None:
                return None, set(), None
            return {}, set(), []

        new_runtimes = _expand_templates(templates)

        if not hasattr(_refresh_templates, "_last_runtimes") or not _refresh_templates._last_runtimes:
            try:
                _existing = await client.get_cloud_runtimes()
                if _existing:
                    _refresh_templates._last_runtimes = _existing
                    _refresh_templates._last_hash = ""
            except Exception:
                pass

        _sorted_runtimes = sorted(new_runtimes, key=lambda r: r.get("name", ""))
        _new_hash = hashlib.md5(json.dumps(_sorted_runtimes, sort_keys=True).encode()).hexdigest()
        if _new_hash == getattr(_refresh_templates, "_last_hash", ""):
            return {}, set(), getattr(_refresh_templates, "_last_runtimes", []) or []

        _old_runtimes = getattr(_refresh_templates, "_last_runtimes", [])
        _new_names = {r["name"] for r in new_runtimes}
        _old_names = {r["name"] for r in _old_runtimes}

        _old_by_name = {r["name"]: r for r in _old_runtimes}
        # 模型快照（顶层 model）变化也要触发重注册——runtime_info 未变
        # 但 worker 新学到了真实模型时，注册 API 才会把 model_name 写进引擎行
        # （夜间/重启后首个任务的「配置回落」归因依赖它）。
        _changed = [r for r in new_runtimes
                    if r["name"] not in _old_by_name
                    or r["runtime_info"] != _old_by_name[r["name"]]["runtime_info"]
                    or r.get("model", "") != _old_by_name[r["name"]].get("model", "")]
        _deleted = _old_names - _new_names

        # [重启空列表回填] worker 重装/重启后 runtime_ids 为空（启动注册可能落在模板表为空
        # 的窗口），此后模板重建且展开内容与存量行 hash 级一致 → diff 永判「无变化」→
        # rid 永不回填心跳列表 → 服务端 100s reap 判 offline、5min re-register 反复标
        # offline-capable（某真机现场实证：40 分钟 0 注册、engines_detected=2 却
        # runtime_ids=[]）。register 是幂等 upsert 且返回权威 ids——runtime_ids 空且本次
        # 有展开条目时强制全量注册一次拿回 rid；loop 侧 `not in runtime_ids` 去重保证幂等，
        # 已有 rid 的正常路径不受影响。
        _forced_backfill = (runtime_ids is not None and not runtime_ids and bool(new_runtimes))
        if _forced_backfill:
            _changed = list(new_runtimes)
            log.info(f"template refresh: forced re-register to backfill rids "
                     f"(worker restarted with empty runtime_ids, {len(_changed)} entries)")

        from src.domains.runtime.engine import os_adapter as _os_adapter
        device = config.get("device_name") or _os_adapter.hostname()

        _new_rid_by_name: dict[str, int] = {}
        if _changed:
            _ids, _ = await client.register(_changed, device_name=device,
                                  cli_version="cloud-worker-1.0", provider="")
            log.info(f"template refresh: {len(_changed)} runtimes updated")
            # register 返回 ids 与 _changed 顺序一致；只回填「新增」条目
            # （老条目 rid 已在心跳列表，重复 append 会致心跳重复）
            # 强制回填路径：rid 对 worker 全是缺失的——全部按「新增」回传，不得被
            # `- _old_names`（DB 存量行同名）滤掉（滤掉 = 拿回 rid 却不进心跳列表）
            _added_names = {r["name"] for r in _changed} - (_old_names if not _forced_backfill else set())
            from src.domains.runtime.engine.agent import _register_partial_ids
            from src.domains.runtime.engine.runtime_id_guard import parse_runtime_id
            _partial = _register_partial_ids(client)
            if _partial:
                _detail = getattr(client, "last_register_detail", None)
                _rid_by_name = {}
                for _d in (_detail if isinstance(_detail, (list, tuple)) else []):
                    if not isinstance(_d, dict):
                        continue
                    _rid = parse_runtime_id(_d.get("id"))
                    _nm = str(_d.get("name") or "").strip().lower()
                    if _nm and _rid is not None:
                        _rid_by_name[_nm] = _rid
                _added_lc = {str(n).strip().lower() for n in _added_names}
                for r in _changed:
                    _nm = str(r["name"]).strip().lower()
                    if _nm in _added_lc and _nm in _rid_by_name:
                        _new_rid_by_name[r["name"]] = _rid_by_name[_nm]
                log.warning(f"template refresh: register reply carried invalid runtime id(s) "
                            f"{_partial}; mapped new rids by name and will re-register to "
                            f"backfill the rest")
            else:
                for r, rid in zip(_changed, _ids or []):
                    if r["name"] in _added_names:
                        _new_rid_by_name[r["name"]] = rid

        if _deleted:
            _offline_runtimes = [{"name": n, "version": "", "healthy": False,
                                   "installed": False, "cli_path": "",
                                   "provider": "", "runtime_type": "cloud",
                                   "runtime_info": "{}"} for n in _deleted]
            await client.register(_offline_runtimes, device_name=device,
                                  cli_version="cloud-worker-1.0", provider="")
            log.info(f"template deleted: {len(_deleted)} runtimes set offline: {_deleted}")

        _refresh_templates._last_runtimes = new_runtimes
        _refresh_templates._last_hash = _new_hash
        # 返回 (new_rid_by_name, deleted)——新增 rid 映射交调用方加入心跳列表
        # （否则注册后无心跳，服务端 100s reap 判 offline——「生而不养」缺陷，
        # 2026-10-28 主仓 :38 与 8081 opencode:devbox:3 双实证）
        return _new_rid_by_name, _deleted, new_runtimes
    except _CRE:
        raise
    except Exception as e:
        log.warning(f"_refresh_templates failed: {e}")
        return None, set(), None


# ===== 盘上账本：收割（W4）与启动对账（W5） =====
# 本进程活跃任务集：收割线程据此**排除正在执行**的箱（任务结束时移除，不会误杀）。
_ACTIVE_TASK_IDS: set = set()
# 130597（平台资源不足）退避表：sandbox_id → 下次可尝试时间（进程内，重启即清）
_SWEEP_RETRY_AFTER: dict = {}
# 退避表条目上限：长跑进程内 dict 防无界增长（超限先清到期条目，再按下次尝试时间淘汰最旧，
# 活跃退避条目在不超限时一条不动）
# <undecided: 需退避表条目峰值测量（长跑 worker 下 130597 风暴规模）再定上限>
_SWEEP_RETRY_AFTER_MAX = max(1, int(os.environ.get("CLOUD_WORKER_SWEEP_BACKOFF_MAX_ENTRIES", "1000")))


def _put_sweep_backoff(sandbox_id: str, retry_at: float, now: float) -> None:
    if sandbox_id:
        _SWEEP_RETRY_AFTER[sandbox_id] = retry_at
    if len(_SWEEP_RETRY_AFTER) <= _SWEEP_RETRY_AFTER_MAX:
        return
    for _sid, _at in [kv for kv in _SWEEP_RETRY_AFTER.items() if kv[1] <= now]:
        _SWEEP_RETRY_AFTER.pop(_sid, None)
    _overflow = len(_SWEEP_RETRY_AFTER) - _SWEEP_RETRY_AFTER_MAX
    if _overflow <= 0:
        return
    for _sid, _at in sorted(_SWEEP_RETRY_AFTER.items(), key=lambda kv: kv[1])[:_overflow]:
        _SWEEP_RETRY_AFTER.pop(_sid, None)


async def _cloud_execute_task_tracked(client, task, engine_name=""):
    _tid = (task or {}).get("id", "") if isinstance(task, dict) else ""
    if _tid:
        _ACTIVE_TASK_IDS.add(_tid)
    try:
        return await _cloud_execute_task(client, task, engine_name)
    finally:
        if _tid:
            _ACTIVE_TASK_IDS.discard(_tid)


def _pcfg_for_ledger_row(provider_configs, rec):
    cfgs = list((provider_configs or {}).values())
    pid = str((rec or {}).get("provider_id") or "")
    if pid:
        for cfg in cfgs:
            if str(cfg.get("provider_id") or "") == pid:
                return cfg
    plat = (rec or {}).get("platform") or ""
    if plat:
        _hits = [cfg for cfg in cfgs if (cfg.get("platform") or "") == plat]
        if len(_hits) == 1:
            return _hits[0]
        if len(_hits) > 1:
            return None
    return cfgs[0] if len(cfgs) == 1 else None


def _platform_adapter_for(pcfg):
    from src.domains.runtime.agents.sandbox.backends import get_adapter
    try:
        return get_adapter((pcfg or {}).get("platform", ""))
    except Exception as _e:  # noqa: BLE001
        log.warning(f"sweep: adapter lookup failed: {_e}")
        return None


def _platform_kill(pcfg, sandbox_id: str) -> tuple:
    ad = _platform_adapter_for(pcfg)
    if ad is None:
        return False, "no adapter for platform"
    try:
        prov = ad.build_provider(audit=None, credential=None, seccomp=None,
                                 alert_engine=None, config=dict(pcfg))
        ok = bool(prov.kill_sandbox(sandbox_id))
        return ok, "" if ok else "platform kill returned failure"
    except Exception as e:  # noqa: BLE001 - 单箱失败不拖垮整轮
        return False, str(e)[:200]


async def _sweep_bind_creating_rows(lg, provider_configs, rows, owner: str) -> int:
    if not rows:
        return 0
    _md_by_sid: dict = {}
    for cfg in list((provider_configs or {}).values()):
        ad = _platform_adapter_for(cfg)
        if ad is None or not hasattr(ad, "list_sandboxes"):
            continue
        try:
            items = await asyncio.to_thread(ad.list_sandboxes, dict(cfg)) or []
        except Exception as _e:  # noqa: BLE001
            log.warning(f"sweep: platform list failed ({cfg.get('platform')}): {_e}")
            continue
        for it in items:
            _md = (it.get("metadata") or {})
            if (_md.get("grape_owner") or "") == owner:
                _md_by_sid[it.get("sandbox_id") or ""] = _md
    bound = 0
    for rec in rows:
        _row_id = rec.get("row") or ""
        for sid, md in _md_by_sid.items():
            if (md.get("grape_row") or "") == _row_id and sid:
                lg.bind(_row_id, sid)
                log.warning(f"sweep: recovered sandbox_id {sid} for creating row {_row_id[:8]} "
                            f"via platform metadata.grape_row")
                bound += 1
                break
    return bound


async def _sandbox_sweep_once(provider_configs, device: str = "") -> dict:
    from src.domains.runtime.agents.sandbox.ledger import (
        get_ledger, owner_tag, LEASE_GRACE, CREATING_TIMEOUT,
    )

    lg = get_ledger()
    if lg is None:
        return {"skipped": "no_instance_anchor"}
    owner = owner_tag()
    now = time.time()
    stats = {"candidates": 0, "killed": 0, "kill_failed": 0, "lost": 0,
             "skipped_active": 0, "skipped_backoff": 0}

    _orphans = [r for r in lg.open_rows(owner=owner) if not (r.get("sandbox_id") or "")]
    if _orphans:
        try:
            _bound = await _sweep_bind_creating_rows(lg, provider_configs, _orphans, owner)
            if _bound:
                stats["recovered"] = _bound
        except Exception as _be:  # noqa: BLE001 - 回查失败不影响其余收割
            log.warning(f"sweep: creating-row recovery failed: {_be}")

    for rec in lg.open_rows(owner=owner):
        sid = rec.get("sandbox_id") or ""
        if not sid:
            if now - float(rec.get("created_at") or now) > CREATING_TIMEOUT:
                lg.drop_row(rec.get("row") or "", "lost",
                            last_error="creating without sandbox_id (platform miss)")
                stats["lost"] += 1
            continue
        _retry_at = _SWEEP_RETRY_AFTER.get(sid)
        if _retry_at and _retry_at > now:
            stats["skipped_backoff"] += 1
            continue
        _tid = rec.get("task_id") or ""
        if _tid and _tid in _ACTIVE_TASK_IDS:
            stats["skipped_active"] += 1
            continue
        try:
            _lease = float(rec.get("lease_expires_at") or 0)
            _hard = float(rec.get("hard_deadline") or 0)
        except Exception as _e:  # noqa: BLE001 - 脏值按「仍活」处理（宁可少杀不误杀）
            log.debug(f"cloud_worker: lease/hard value unparseable (treat as alive): {_e}")
            continue
        if (_lease and now < _lease + LEASE_GRACE) and (not _hard or now <= _hard):
            continue
        stats["candidates"] += 1
        _pcfg = _pcfg_for_ledger_row(provider_configs, rec)
        if _pcfg is None:
            log.warning(f"sweep: no provider config for sandbox {sid} "
                        f"(provider_id={rec.get('provider_id')!r}) — reported only")
            continue
        _ok, _err = await asyncio.to_thread(_platform_kill, _pcfg, sid)
        if _ok:
            lg.set_state(sid, "killed")
            _SWEEP_RETRY_AFTER.pop(sid, None)
            stats["killed"] += 1
            log.info(f"sweep: reaped idle sandbox {sid} "
                     f"(task={_tid or '-'} purpose={rec.get('purpose') or 'task'})")
            continue
        # 130597 = 平台资源不足：退避留痕，不硬顶（红线 N3）
        if "130597" in str(_err):
            _attempts = int(rec.get("kill_attempts") or 0) + 1
            # 130597 sweep 退避：步长 60s / 上限 300s —— 临时默认（env 可覆盖），
            # <undecided: 需平台资源不足事件持续时长分布测量定步长与上限>
            _step = max(1, int(os.environ.get("CLOUD_WORKER_SWEEP_BACKOFF_STEP_S", "60")))
            _cap = max(_step, int(os.environ.get("CLOUD_WORKER_SWEEP_BACKOFF_CAP_S", "300")))
            _backoff = min(_cap, _step * max(1, _attempts))
            _put_sweep_backoff(sid, now + _backoff, now)
            log.warning(f"sweep: platform resource busy (130597) killing {sid}, "
                        f"backoff {_backoff}s (attempt {_attempts})")
        lg.bump_kill_attempts(sid, f"sweep kill failed: {_err}")
        stats["kill_failed"] += 1
        log.warning(f"sweep: kill failed for {sid} (attempts now "
                    f"{int(rec.get('kill_attempts') or 0) + 1}); will retry next round: {_err}")
    if any(v for k, v in stats.items() if k in ("killed", "kill_failed", "lost", "recovered")):
        log.info(f"sweep round: {stats}")
    return stats


async def _periodic_observe_once(provider_configs, client, device: str = "") -> dict:
    """Platform list × ledger → Worker 上报 observed；不 kill、不跨 owner。"""
    from datetime import datetime, timezone
    from src.domains.runtime.agents.sandbox.ledger import get_ledger, owner_tag
    lg = get_ledger()
    if lg is None:
        return {"skipped": "no_ledger"}
    owner = owner_tag()
    stats = {"observed": 0, "lost": 0, "platform_errors": 0}
    for _pid_key, cfg in list((provider_configs or {}).items()):
        ad = _platform_adapter_for(cfg)
        if ad is None or not hasattr(ad, "list_sandboxes"):
            continue
        try:
            items = await asyncio.to_thread(ad.list_sandboxes, dict(cfg))
        except Exception as _e:  # noqa: BLE001
            stats["platform_errors"] += 1
            continue
        if items is None:
            continue
        _pid = str(cfg.get("provider_id") or _pid_key)
        _seen = set()
        _batch: list = []
        for it in items:
            _sid = str(it.get("sandbox_id") or "")
            if not _sid:
                continue
            _seen.add(_sid)
            _rec = lg.get(sandbox_id=_sid) or {}
            _md = it.get("metadata") or {}
            if not _rec and str(_md.get("grape_owner") or "") != owner:
                continue
            _state = str(it.get("state") or "running")
            _gen = int(_rec.get("generation") or 0)
            _task = str(_rec.get("task_id") or _md.get("grape_task_id") or _md.get("task_id") or "")
            _batch.append({
                "provider_id": _pid, "instance_id": str(_rec.get("row") or ""),
                "sandbox_id": _sid, "state": _state,
                "generation": _gen, "task_id": _task,
                "observed_at": datetime.now(timezone.utc).isoformat(),
            })
        if _batch:
            try:
                _res = await client.report_sandbox_observed_batch(_batch)
                stats["observed"] += int((_res or {}).get("accepted") or 0)
            except Exception as _e:  # noqa: BLE001
                log.debug(f"periodic observe batch report failed provider={_pid}: {_e}")
        for _rec in lg.open_rows(owner=owner):
            _sid = str(_rec.get("sandbox_id") or "")
            if not _sid or str(_rec.get("provider_id") or "") != _pid or _sid in _seen:
                continue
            try:
                await client.report_sandbox_observed(
                    provider_id=_pid, sandbox_id=_sid, state="lost",
                    generation=int(_rec.get("generation") or 0) + 1,
                    worker_id=owner, task_id=str(_rec.get("task_id") or ""),
                    observed_at=datetime.now(timezone.utc).isoformat())
                lg.set_state(_sid, "lost", last_error="platform has no such sandbox (periodic observe)")
                stats["lost"] += 1
            except Exception as _e:  # noqa: BLE001
                log.debug(f"periodic observe lost report failed {_sid}: {_e}")
    return stats


async def _periodic_observe_loop(provider_configs, client, device: str = ""):
    try:
        _interval = max(30, int(os.environ.get("CLOUD_WORKER_RECONCILE_INTERVAL", "300")))
    except Exception:  # noqa: BLE001
        _interval = 300
    while True:
        await asyncio.sleep(_interval)
        try:
            _stats = await _periodic_observe_once(provider_configs, client, device)
            if _stats.get("observed") or _stats.get("lost") or _stats.get("platform_errors"):
                log.info(f"periodic observe: {_stats}")
        except asyncio.CancelledError:
            raise
        except Exception as _e:  # noqa: BLE001
            log.warning(f"periodic observe round failed: {_e}")


async def _sandbox_sweep_loop(provider_configs, device: str = ""):
    try:
        _interval = max(10, int(os.environ.get("CLOUD_WORKER_SWEEP_INTERVAL", "60")))
    except Exception:  # noqa: BLE001 - 脏值按 60s
        _interval = 60
    while True:
        await asyncio.sleep(_interval)
        try:
            _cfgs = _provider_configs or provider_configs or {}
            await _sandbox_sweep_once(_cfgs, device)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - 单轮失败不终止循环
            log.warning(f"sandbox sweep round failed: {e}")


async def _reconcile_sandboxes_on_startup(provider_configs, device: str = "") -> dict:
    from src.domains.runtime.agents.sandbox.ledger import get_ledger, owner_tag, TERMINAL_STATES

    lg = get_ledger()
    if lg is None:
        log.info("startup reconcile: skipped (no instance anchor — ledger disabled)")
        return {"skipped": "no_instance_anchor"}
    owner = owner_tag()
    _platform: dict = {}
    _plat_err: list = []
    _unsupported: list = []
    # [QA-R2/QA-R3] 只有「本轮 list 成功」的 provider 才允许判 lost——
    # 平台抖动/凭据暂不可用时若无条件按差集置 lost，会把本实例全部未终结行
    # 一次性打成终态（lost ∈ TERMINAL_STATES），残留箱从此失去唯一收割依据。
    # 「成功」包含两层：抛错（平台不可达）与返回 None（契约=不支持，见
    # backends/api.py list_sandboxes「不支持时返回 None」——CubeSandboxAdapter
    # SDK ImportError 时同样返回 None）都不能算「清点为 0 个箱」。
    _listed_pids: set = set()
    for _pid_key, cfg in list((provider_configs or {}).items()):
        ad = _platform_adapter_for(cfg)
        if ad is None or not hasattr(ad, "list_sandboxes"):
            continue
        try:
            items = await asyncio.to_thread(ad.list_sandboxes, dict(cfg))
        except Exception as _e:  # noqa: BLE001 - 平台不可达只报告，不判 lost
            _plat_err.append(str(_e)[:120])
            continue
        if items is None:
            # [QA-R3] None = 「不支持/SDK 不可用」，不是「空平台」——
            # 当作空列表会把该 provider 下所有未终结行误判 lost。只留痕、不计数。
            _unsupported.append(str(cfg.get("provider_id") or _pid_key))
            continue
        _listed_pids.add(str(cfg.get("provider_id") or _pid_key))
        for it in items:
            _sid = it.get("sandbox_id") or ""
            if _sid:
                _platform[_sid] = it
    _rows = lg.rows()
    _ledger_ids = {r.get("sandbox_id") for r in _rows if r.get("sandbox_id")}
    _lost = 0
    for rec in _rows:
        _sid = rec.get("sandbox_id") or ""
        if not _sid or (rec.get("state") or "") in TERMINAL_STATES:
            continue
        _rec_pid = str(rec.get("provider_id") or "")
        if not _rec_pid or _rec_pid not in _listed_pids:
            continue
        if _sid not in _platform:
            lg.set_state(_sid, "lost", last_error="platform has no such sandbox (startup reconcile)")
            _lost += 1
    # 平台有账本无：只报告，按 purpose 分列（不自动杀——D3）
    # metadata 回查上限 <undecided: 需对账规模与可领取时延预算测量定默认值>
    try:
        _cap = max(1, int(os.environ.get("CLOUD_WORKER_RECONCILE_MAX_METADATA", "200")))
    except Exception:  # noqa: BLE001
        _cap = 200
    _unknown = [sid for sid in _platform if sid not in _ledger_ids]
    _by_purpose: dict = {}
    _mine = 0
    # [QA-O2] 启动对账不得拖住可领取任务：metadata 回查设总预算
    # （CLOUD_WORKER_RECONCILE_BUDGET_S，默认 10s），超预算只报告已查到的部分。
    # <undecided: 需对账规模与可领取时延预算测量定默认预算>
    try:
        _budget_s = max(0.0, float(os.environ.get(
            "CLOUD_WORKER_RECONCILE_BUDGET_S", "10")))
    except Exception:  # noqa: BLE001 - 脏值按默认
        _budget_s = 10.0
    _meta_deadline = time.monotonic() + _budget_s
    _budget_hit = False
    for sid in _unknown[:_cap]:
        if time.monotonic() > _meta_deadline:
            _budget_hit = True
            log.warning(f"startup reconcile: metadata lookup budget {_budget_s:.0f}s "
                        f"exceeded, {len(_unknown) - _unknown.index(sid)} candidate(s) "
                        f"left unlabeled this round")
            break
        _md = _platform[sid].get("metadata") or {}
        if not _md:
            for cfg in list((provider_configs or {}).values()):
                ad = _platform_adapter_for(cfg)
                if ad is None or not hasattr(ad, "sandbox_metadata"):
                    continue
                try:
                    _md = await asyncio.to_thread(ad.sandbox_metadata, dict(cfg), sid) or {}
                    break
                except Exception:  # noqa: BLE001
                    _md = {}
        _who = (_md.get("grape_owner") or "unknown")
        if _who == "unknown":
            _by_purpose["unknown"] = _by_purpose.get("unknown", 0) + 1
            continue
        if _who == "server":
            _by_purpose["server"] = _by_purpose.get("server", 0) + 1
            continue
        if _who != owner:
            _by_purpose["other_owner"] = _by_purpose.get("other_owner", 0) + 1
            continue
        _mine += 1
        _pp = (_md.get("grape_purpose") or "unknown")
        _by_purpose[_pp] = _by_purpose.get(_pp, 0) + 1
    _report = {
        "ledger_rows": len(_rows),
        "platform_sandboxes": len(_platform),
        "ledger_only_lost": _lost,
        "platform_only_total": len(_unknown),
        "platform_only_by_purpose": _by_purpose,
        "platform_only_mine": _mine,
        "platform_errors": _plat_err,
        "platform_unsupported": _unsupported,
        "metadata_budget_exceeded": _budget_hit,
    }
    if _lost or _unknown:
        log.warning(f"startup reconcile (report-only, no auto-kill): {_report}")
        if _mine:
            log.warning(f"startup reconcile: {_mine} platform sandbox(es) carry "
                        f"grape_owner={owner} but are missing from the on-disk ledger "
                        f"(before={_by_purpose}) — reported only per D3")
    else:
        log.info(f"startup reconcile: clean ({_report})")
    return _report


def _retire_revoked_credential(reason: str) -> None:
    """凭据吊销时退役自己的 unit，再把原因交给调用方退出。

    只退出不退役不够：unit 仍带 Restart=on-failure 与开机自启的 wants 软链，
    主控重启后 systemd 会再拉起一轮注定 401 的进程，直到按地址鉴权预算把整个
    来源地址 ban 掉（#4347）。
    """
    from src.domains.runtime.engine.worker_retire import retire_unit
    retire_unit(f"credential revoked ({reason})")


async def _cloud_run_loop(client, runtime_ids, config, engine_by_rid, installed, device_name):
    """cloud_worker 主循环——复用 agent.py 的 run_loop，注入 _execute_fn。

    另起后台任务定期刷新模板（60s）→ 对比 runtime_info → 变化的更新。
    runtime_ids 传 list（原地修改共享引用）——refresh 下线的引擎从中剔除，
    否则 run_loop 的心跳会把已下线引擎刷回 online（心跳 UPDATE 无条件 online）。
    """
    from src.domains.runtime.engine.agent import _run_loop as run_loop  # [沙箱迁移] main 谱系为 _run_loop（私有名）；签名含 _execute_fn 注入位
    from src.domains.runtime.engine.agent import _note_credential_invalid
    from src.domains.runtime.engine.client import CredentialRevokedError

    # rid → name 反查（engine_by_rid 是 rid→实例名）
    _name_by_rid = {rid: (nm or "").split("-")[0] for rid, nm in (engine_by_rid or {}).items()}

    # 后台模板刷新任务
    # [spec §6.2/§6.3] 每 5 个刷新周期(~5min)顺路调 whoami: 改名跟随 + 身份守护 +
    # 401/403 自杀计数(低频探测, 连续 3 次 401/403 ≈ 3min 新鲜证据即判吊销——比
    # 心跳路径的 N=10 更快, 因为 whoami 每次都是直接证据而非间接超时)
    _whoami_401_streak = 0
    _whoami_tick = 0
    # [探测重试 2026-11-04] 模板探测失败计数（run_loop 里注册后首轮赋值；refresh loop
    # 依据它决定是否重跑 provider 上报+探测）
    _probe_fail_count = 0
    # [新模板看护 2026-11-20 用户裁定] 平台侧模板 id 快照（provider 键 → id 集合）：
    # refresh 循环每 60s 轻量 list_templates 对比，发现新增 → set 探测唤醒事件。
    _last_platform_tids: dict = {}

    async def _template_refresh_loop():
        nonlocal _whoami_401_streak, _whoami_tick, _probe_fail_count
        _fail_streak = 0
        _base_interval = config.get("refresh_base_interval", 60)
        _fail_threshold = int(config.get("refresh_fail_threshold", 3))
        _max_interval = config.get("refresh_max_interval", 600)
        while True:
            _interval = _base_interval if _fail_streak < _fail_threshold else min(
                _base_interval * (2 ** (_fail_streak - _fail_threshold)), _max_interval)
            await asyncio.sleep(_interval)
            try:
                _new_rid_by_name, _deleted, _all_runtimes = await _refresh_templates(client, config, runtime_ids)
                await _refresh_provider_configs(client)
                _fail_streak = 0
                # [探测重试] 由 _amain 内 _probe_retry_loop 负责（跨函数作用域不可达）
                # [新模板看护 2026-11-20] 平台侧模板 id 集合变更检测（轻量元数据扫描，
                # 不建箱）：与 _report_providers_once 同款 list_templates 调用。发现新增
                # id → set config["probe_watch_trigger"] 唤醒探测循环（负缓存挡已探模板，
                # 只建箱探测新增 id）。扫描失败不更新该 provider 的快照（瞬时故障不
                # 掩盖下轮变更）；首轮只建快照不触发（启动探测批已覆盖）。
                _evt = config.get("probe_watch_trigger")
                if _evt is not None:
                    _seen: dict = {}
                    for _pc in list((_provider_configs or {}).values()):
                        _ep = (_pc.get("api_url") or _pc.get("endpoint") or "").strip()
                        _pk = (_pc.get("name") or _ep or "").strip()
                        if not _pk:
                            continue
                        _old_ids = _last_platform_tids.get(_pk)
                        if not _ep:
                            _seen[_pk] = _old_ids or set()
                            continue
                        try:
                            from src.domains.runtime.agents.sandbox.backends import get_adapter as _ga
                            _ad = _ga(_pc.get("platform", ""))
                            if not _ad or not hasattr(_ad, "list_templates"):
                                _seen[_pk] = _old_ids or set()
                                continue
                            _extra_cfg = _pc.get("extra_config") or {}
                            # to_thread：list_templates 是同步网络调用——本循环 60s 一轮
                            # （_report_providers_once 的同款调用频次低得多），阻塞事件循环
                            # 会拖心跳/claim 调度。
                            _scan = await asyncio.to_thread(_ad.list_templates, {
                                "api_url": _ep,
                                "api_key": _pc.get("api_key", ""),
                                **({"gateway_ip": _extra_cfg["gateway_ip"]}
                                   if _extra_cfg.get("gateway_ip") else {}),
                                **({"gateway_url": _extra_cfg["gateway_url"]}
                                   if _extra_cfg.get("gateway_url") else {}),
                            })
                            if _scan is None:
                                # SDK 未装：不可扫描——保留旧快照
                                _seen[_pk] = _old_ids or set()
                                continue
                            _seen[_pk] = {(t.get("template_id") or "").strip()
                                          for t in (_scan or [])
                                          if (t.get("template_id") or "").strip()}
                        except Exception as _se:
                            # 扫描失败：沿用旧快照——平台恢复后新增 id 仍能被 diff 出
                            _seen[_pk] = _old_ids or set()
                            log.debug(f"[engine-probe] watch scan failed for {_pk}: {_se}")
                    _new_tids = set()
                    for _pk, _ids in _seen.items():
                        if _pk in _last_platform_tids:
                            _new_tids |= (_ids - _last_platform_tids[_pk])
                    # provider 消失 → 清其快照（回来时重新基线，不误触发）
                    for _pk in list(_last_platform_tids.keys()):
                        if _pk not in _seen:
                            del _last_platform_tids[_pk]
                    _last_platform_tids.clear()
                    _last_platform_tids.update(_seen)
                    if _new_tids:
                        log.info(f"[engine-probe] watch: {len(_new_tids)} new platform "
                                 f"template id(s) detected, waking probe loop: "
                                 f"{sorted(t[:16] for t in _new_tids)}")
                        _evt.set()
                # ---- whoami: 改名跟随/身份守护/401 自杀（spec §6.2/§6.3）----
                _whoami_tick += 1
                if _whoami_tick % 5 == 0:
                    from src.domains.runtime.engine.client import CredentialRevokedError as _CRE
                    try:
                        await _whoami_follow_and_guard(client)
                        _whoami_401_streak = 0
                    except RuntimeError:
                        raise
                    except _CRE as _we:
                        _whoami_401_streak += 1
                        log.warning(f"[whoami] auth failure streak={_whoami_401_streak}: {_we}")
                        # [N=5 用户裁定 2026-10-30] 401 是确定性证据(网络抖动产生超时/连接错误而非 401),
                        # 5 次(~75s)足够容错真 TLS hiccup 又不拖吊销判定
                        if _whoami_401_streak >= 5:
                            log.error("credential revoked (whoami 401/403 x5), retiring")
                            # 先落终态再退役：重启后由启动闸门零 HTTP 拦下；unit 退场
                            # （disable --now）挡住 systemd 的 Restart + 开机 wants 软链。
                            _note_credential_invalid(client, device_name, installed,
                                                     reason="401/403 on whoami x5")
                            _retire_revoked_credential("whoami 401/403 x5")
                            import sys as _sys
                            _sys.exit(1)
                    except Exception as _we:
                        log.warning(f"[whoami] follow failed: {_we}")
                # 新引擎加进心跳列表（原地 append，run_loop 共享此 list）——
                # 「生而不养」缺陷修复：增量注册的新 rid 若不进心跳列表，
                # 服务端 100s 内 reap 判 offline（主仓 :38 与 8081 opencode:devbox:3 双实证）
                from src.domains.runtime.engine.instances import instance_name as _insn
                # [身份锚定] 无条件同步 re-register 动态视图——改名时 rid 不变（锚命中 UPDATE），
                # added 循环不触发（rid 已在心跳列表），旧版仅在 added 时同步会让 5min re-register
                # 用旧名快照把引擎名写回（s14 被 re-register 覆盖回 s13 实测根因）
                # [云 worker 领取修复] 只有本次刷新拿到了真实的模板结果才覆盖已注册清单；
                # None = 拉取失败/未知（含 499、超时、平台不可达），沿用上一份快照，
                # 否则一次失败就会把清单清空 → register([]) → runtime_ids 归零 → 永不 claim。
                if _all_runtimes is not None:
                    _installed_live[:] = _all_runtimes
                for _n, _rid in (_new_rid_by_name or {}).items():
                    if _rid and _rid not in runtime_ids:
                        runtime_ids.append(_rid)
                        engine_by_rid[_rid] = _insn(_n, device_name, 0)
                        _name_by_rid[_rid] = _n
                        log.info(f"runtime {_n} (rid={_rid}) added to heartbeat list")
                # 下线引擎从心跳列表剔除（原地 remove，run_loop 共享此 list）
                for _dn in (_deleted or set()):
                    for _rid in [r for r in runtime_ids if _name_by_rid.get(r) == _dn]:
                        runtime_ids.remove(_rid)
                        _installed_live[:] = [r for r in _installed_live if r.get("name") != _dn]
                        log.info(f"runtime {_dn} (rid={_rid}) removed from heartbeat list")
            except _CRE:
                # [401 自杀修复] 凭据吊销: 每轮 refresh 直接计数(不占 5 周期 whoami 位),
                # N=10 与 spec §6.3 心跳口径一致(~150s 判定)
                _whoami_401_streak += 1
                log.warning(f"[refresh] credential revoked streak={_whoami_401_streak}")
                # [N=5 用户裁定 2026-10-30] 同 whoami 路径统一(原 10 偏保守——401 确定性证据无需长窗口)
                if _whoami_401_streak >= 5:
                    log.error("credential revoked (refresh 401 x5), retiring")
                    _note_credential_invalid(client, device_name, installed,
                                             reason="401 on template refresh x5")
                    _retire_revoked_credential("refresh 401 x5")
                    import sys as _sys
                    _sys.exit(1)
            except Exception as e:
                _fail_streak += 1
                log.warning(f"template refresh failed (streak={_fail_streak}): {e}")

    # [换名收敛] installed 动态视图——agent._run_loop 的定期 re-register（5min）用闭包参数
    # installed 全量重注册；传启动快照会把 refresh 已下线的旧名行反复复活（s1→s2 换名实测：
    # refresh 删 19/20 → re-register 用快照重注 19/20）。refresh 的 added/deleted 原地同步本列表。
    _installed_live = list(installed or [])
    _orig_installed = installed

    _refresh_task = asyncio.create_task(_template_refresh_loop())
    log.info(f"run_loop starting: runtime_ids={runtime_ids} poll={config['poll_interval']}s")
    try:
        await run_loop(
            client, runtime_ids,
            poll_interval=config["poll_interval"],
            heartbeat_interval=config["heartbeat_interval"],
            max_concurrent=config["max_concurrent"],
            engine_by_rid=engine_by_rid,
            installed=_installed_live,
            device_name=device_name,
            # 注入云沙箱执行函数（tracked 版：登记活跃任务集，收割线程据此排除在跑任务）
            _execute_fn=_cloud_execute_task_tracked,
            claim_wait_seconds=config.get("claim_wait_seconds", 0.0),
        )
    except CredentialRevokedError as _revoked:
        # claim(共享 run_loop 已落一次)/心跳/任务执行期的 401 从这里穿出。先落终态
        # 再退役上抛：重启后由启动闸门零 HTTP 拦下，unit 也不再被 systemd 拉起——
        # 只退出的话两条重启通道（daemon 与 systemd）都会把同一条 401 再打一轮。
        _note_credential_invalid(client, device_name, _installed_live,
                                 reason=f"credential revoked in run loop ({_revoked})")
        _retire_revoked_credential(str(_revoked))
        raise
    finally:
        _refresh_task.cancel()
        try:
            await _refresh_task
        except asyncio.CancelledError:
            pass


def _startup_engine_by_rid(client, ids, runtimes, device_name):
    from src.domains.runtime.engine.agent import (
        _engine_by_rid_from_register, _register_partial_ids,
    )
    engine_by_rid = _engine_by_rid_from_register(client, ids, runtimes, device_name)
    partial_ids = _register_partial_ids(client)
    if partial_ids:
        log.warning(
            f"cloud_worker register reply carried invalid runtime id(s) {partial_ids}; "
            f"mapped rids to engines by name, missing engine(s) will be backfilled "
            f"by the periodic re-register")
    return engine_by_rid


_WORKER_JOB_CAPABILITIES = ("probe", "health", "scan", "observe", "cleanup",
                            "check_template", "kill_sandbox", "validate_cred")


def _worker_job_capabilities() -> list:
    """本包能执行的 job_type（能力协商；与 ``_WORKER_JOB_HANDLER_DECLS`` 同源）。"""
    return list(_WORKER_JOB_CAPABILITIES)


# scan 快照上报上限（安全阀，不是业务口径）：超过则显式 truncated=True，
# mgmt reconcile 据此跳过 missing/禁用判定；正常规模（<5000 模板）全量上报。
_SCAN_TEMPLATE_REPORT_LIMIT = 5000


# Command/Registry：维护型 job_type -> handler 方法名。声明顺序与
# ``_WORKER_JOB_CAPABILITIES`` 去掉 probe 后的顺序一致（测试锁定两者同源），
# 分派只查本表，不再维护 if/elif 链。
_WORKER_JOB_HANDLER_DECLS: "tuple[tuple[str, str], ...]" = (
    ("health", "health"),
    ("scan", "scan"),
    ("observe", "observe"),
    ("cleanup", "cleanup"),
    ("check_template", "check_template"),
    ("kill_sandbox", "kill_sandbox"),
    ("validate_cred", "validate_cred"),
)


def _worker_job_adapter(pcfg: dict):
    """解析维护型 job 的 adapter；缺失即失败，保持既有 fail-closed 口径。"""
    from src.domains.runtime.agents.sandbox.backends import get_adapter
    adapter = get_adapter(str(pcfg.get("platform") or ""))
    if adapter is None:
        raise RuntimeError("adapter unavailable")
    return adapter


class _WorkerJobHandlers:
    """Worker 侧维护型 job 的 Command 集合。

    每个 handler 统一签名 ``async (pcfg, template_ref, payload) -> dict``；handler
    内部语义与原 if 链分支逐行一致，仅把闭包变量 ``client``/``device`` 改成构造注入，
    以便测试用 mock handler 断言路由。
    """

    def __init__(self, client, device: str):
        self.client = client
        self.device = str(device or "")

    async def health(self, pcfg: dict, template_ref: str = "",
                     payload: dict | None = None) -> dict:
        adapter = _worker_job_adapter(pcfg)
        healthy, reason = await asyncio.to_thread(adapter.health_check, pcfg)
        return {"healthy": bool(healthy), "reason": str(reason or "")[:500]}

    async def observe(self, pcfg: dict, template_ref: str = "",
                      payload: dict | None = None) -> dict:
        adapter = _worker_job_adapter(pcfg)
        if not hasattr(adapter, "list_sandboxes"):
            raise RuntimeError("list_sandboxes unsupported")
        items = await asyncio.to_thread(adapter.list_sandboxes, pcfg)
        if items is None:
            raise RuntimeError("list_sandboxes unsupported")
        from datetime import datetime, timezone
        _evs = []
        for it in (items or []):
            _sid = str(it.get("sandbox_id") or "")
            if not _sid:
                continue
            _md = dict(it.get("metadata") or {})
            _evs.append({
                "provider_id": str(pcfg.get("provider_id") or ""),
                "sandbox_id": _sid,
                "state": str(it.get("state") or "running"),
                "generation": 0,
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "task_id": str(_md.get("grape_task_id") or ""),
                # [P1 2026-12-19] 模板元数据随 observed 上报，服务端有值才落库。
                "template_id": str(it.get("template_id") or _md.get("grape_template_id") or ""),
                "template_name": str(it.get("template_name") or _md.get("grape_template_name") or ""),
                "engine_type": str(it.get("engine_type") or _md.get("grape_engine_type") or ""),
            })
        if _evs:
            await self.client.report_sandbox_observed_batch(_evs)
        return {"observed": len(_evs)}

    async def cleanup(self, pcfg: dict, template_ref: str = "",
                      payload: dict | None = None) -> dict:
        adapter = _worker_job_adapter(pcfg)
        # 适配器可能完全没有 list_sandboxes（DevBox 旧实现缺失曾导致 AttributeError
        # 反复投递进死信）。缺失/返回 None 都显式判 unsupported：job 成功结束并
        # 回报原因，不再重试、不再刷死信。
        _list_fn = getattr(adapter, "list_sandboxes", None)
        if not callable(_list_fn):
            return {"killed": [], "status": "unsupported",
                    "reason": "list_sandboxes not implemented by adapter"}
        items = await asyncio.to_thread(_list_fn, pcfg)
        if items is None:
            return {"killed": [], "status": "unsupported",
                    "reason": "list_sandboxes unsupported"}
        killed = []
        for it in (items or []):
            md = dict((it or {}).get("metadata") or {})
            if str(md.get("grape_purpose") or "").lower() != "probe":
                continue
            if str((it or {}).get("state") or "").lower() not in ("running", "creating", "pending"):
                continue
            sid = str((it or {}).get("sandbox_id") or "")
            if sid and await asyncio.to_thread(adapter.kill_sandbox, pcfg, sid):
                killed.append(sid)
        return {"killed": killed}

    async def validate_cred(self, pcfg: dict, template_ref: str = "",
                            payload: dict | None = None) -> dict:
        # 凭据延迟校验（文档 §10.22.0）：Worker 侧唯一执行只读探活。
        # 成功 = 平台接受凭据；401/403 = invalid（不重试，服务端落 invalid）；
        # 其它异常（网络/超时）= 让 job failed 走退避重试，Provider 保持 pending。
        adapter = _worker_job_adapter(pcfg)
        try:
            _tpls = await asyncio.to_thread(adapter.list_templates, pcfg)
        except Exception as _ve:
            _vmsg = str(_ve)
            _vlow = _vmsg.lower()
            if ("401" in _vmsg or "403" in _vmsg or "unauthorized" in _vlow
                    or "forbidden" in _vlow or "invalid api key" in _vlow
                    or "authentication" in _vlow):
                return {"status": "invalid",
                        "error": ("platform rejected the credential: "
                                  + _vmsg[:400])}
            raise
        if _tpls is None:
            return {"status": "invalid",
                    "error": "list_templates unsupported by this adapter"}
        return {"status": "ok", "templates": len(_tpls or [])}

    async def check_template(self, pcfg: dict, template_ref: str = "",
                             payload: dict | None = None) -> dict:
        adapter = _worker_job_adapter(pcfg)
        tpls = await asyncio.to_thread(adapter.list_templates, pcfg)
        if tpls is None:
            raise RuntimeError("list_templates unsupported")
        _ref = str((payload or {}).get("template_id") or template_ref or "")
        _hit = next((t for t in (tpls or [])
                     if isinstance(t, dict)
                     and str(t.get("template_id") or "") == _ref), None)
        if _hit is None:
            return {"status": "not_found",
                    "error": f"template {_ref} not found on platform"}
        _st = str(_hit.get("status") or "").lower()
        if _st in ("ready", "ok"):
            return {"status": "ok", "error": ""}
        return {"status": "not_ready",
                "error": f"template {_ref} status={_st or 'unknown'}"}

    async def kill_sandbox(self, pcfg: dict, template_ref: str = "",
                           payload: dict | None = None) -> dict:
        adapter = _worker_job_adapter(pcfg)
        _sid = str((payload or {}).get("sandbox_id") or template_ref or "")
        if not _sid:
            raise RuntimeError("kill_sandbox requires sandbox id")
        _ok = await asyncio.to_thread(adapter.kill_sandbox, pcfg, _sid)
        return {"status": "killed" if _ok else "kill_failed",
                "sandbox_id": _sid}

    async def scan(self, pcfg: dict, template_ref: str = "",
                   payload: dict | None = None) -> dict:
        adapter = _worker_job_adapter(pcfg)
        scanned = await asyncio.to_thread(adapter.list_templates, pcfg)
        if scanned is None:
            raise RuntimeError("list_templates unsupported")
        _tpls = []
        for t in (scanned or []):
            if not isinstance(t, dict) or not t.get("template_id"):
                continue
            _tpls.append({"template_id": t.get("template_id", ""),
                          "alias": t.get("name", ""),
                          "status": str(t.get("status") or ""),
                          "description": t.get("description", "")})
        _rep = {}
        if _tpls:
            _rep = await self.client.sandbox_provider_report(
                platform=str(pcfg.get("platform") or ""),
                device_name=self.device, templates=_tpls, template_engines=[]) or {}
        # 真实计数回传（文档 §10.22.6）：added/updated 来自服务端 UPSERT 结果；
        # templates 快照供 mgmt 在 job 终态时计算 disabled（纯 DB 写）。
        # [P1-3] 原实现静默截断 _tpls[:500]：mgmt reconcile 把未出现的模板当
        # missing → 启用中的模板被整段误禁用。改为上报全量（安全上限内），超限时
        # 显式 truncated=True，由 reconcile 跳过 missing/禁用判定。
        _truncated = len(_tpls) > _SCAN_TEMPLATE_REPORT_LIMIT
        return {"scanned": len(_tpls),
                "valid": len([t for t in _tpls
                              if t.get("status", "").lower() in ("ready", "ok")]),
                "added": int((_rep or {}).get("added") or 0),
                "updated": int((_rep or {}).get("updated") or 0),
                "disabled": int((_rep or {}).get("disabled") or 0),
                "templates": _tpls[:_SCAN_TEMPLATE_REPORT_LIMIT],
                "templates_total": len(_tpls),
                "templates_truncated": _truncated}

def _build_worker_job_registry(handlers: "_WorkerJobHandlers") -> dict:
    """构建 job_type -> handler 注册表；重复键/缺 handler 在启动期立即失败。"""
    registry: dict = {}
    for job_type, handler_name in _WORKER_JOB_HANDLER_DECLS:
        if job_type in registry:
            raise RuntimeError(f"duplicate worker job handler: {job_type}")
        handler = getattr(handlers, handler_name, None)
        if handler is None or not callable(handler):
            raise RuntimeError(f"worker job handler missing: {handler_name}")
        registry[job_type] = handler
    return registry


async def _dispatch_worker_job(registry: dict, pcfg: dict, job_type: str,
                               template_ref: str = "",
                               payload: dict | None = None) -> dict:
    """按注册表分派维护型 job；未注册的 job_type 明确失败，不静默降级为 probe。"""
    handler = registry.get(str(job_type or "").lower())
    if handler is None:
        raise RuntimeError(f"unsupported job_type {job_type}")
    return await handler(pcfg, template_ref, payload)


def _probe_executor_enabled() -> bool:
    """Worker 侧始终参与 job claim（文档 §10.23）。

    历史 ``PROBE_EXECUTOR=mgmt``（控制面代执行）已删除；env 不再读取，
    否则会出现「mgmt 不执行 + Worker 不 claim = 双方都不执行」的空洞。
    """
    return True


def _init_sandbox_components_or_raise():
    """Fail-closed sandbox/policy initialisation for the cloud worker."""
    try:
        from src.domains.runtime.agents.sandbox.bootstrap import init_sandbox_components
        init_sandbox_components()
    except Exception as e:
        log.error("sandbox/policy init failed (fail-closed): %s", type(e).__name__)
        raise


def main():
    os.environ.setdefault("GRAPE_RUNTIME_MODE", "cloud_worker")

    config = _load_config()

    if not config.get("enabled", True):
        print("cloud_worker is disabled (enabled=false in config or CLOUD_WORKER_ENABLED env), exiting", file=sys.stderr)
        sys.exit(0)

    # [P0 auto-probe 默认关闭 2026-12-18] 启动即打一条运维证据（journalctl 可 grep），
    # 随后所有自动探测调用点共用同一个开关；Probe 只由 Admin 显式触发。
    if _auto_template_probe_enabled():
        log.warning("[engine-probe] auto probe ENABLED by CLOUD_WORKER_AUTO_TEMPLATE_PROBE; "
                    "worker startup may create temporary probe sandboxes")
    else:
        log.info("[engine-probe] auto probe disabled (CLOUD_WORKER_AUTO_TEMPLATE_PROBE unset/0); "
                 "templates reported without engines, manual Admin Probe only")
    os.environ.setdefault("GRAPE_WORKER_PROVIDER", config.get("provider", "devbox"))
    # [变量统一] 把 cloud_worker 自有配置映射到 agent.py 的 RUNTIME_* 命名空间——
    # _run_loop（agent.py，两类 worker 共用）深处的自动升级读 RUNTIME_SERVER_URL/
    # RUNTIME_TOKEN，此前变量名不匹配导致沙箱 worker 升级链路断（"missing server
    # or token" 无限重试）。沙箱分支未上线、无存量机器，直接收敛不保留别名。
    os.environ.setdefault("RUNTIME_SERVER_URL", config["server_url"])
    # [key 机制废弃 2026-10-29 用户裁定] 鉴权唯一来源：CLOUD_WORKER_TOKEN env
    # （rta_ 凭据，页面「生成凭据」→ 一键安装注入）。原 cloud-local.key 文件机制删除——
    # 普通普通 worker 从来只认 RUNTIME_TOKEN env，cloud worker 双轨收敛为同一心智模型。
    worker_key = os.environ.get("CLOUD_WORKER_TOKEN", "").strip()
    if not worker_key:
        print("CLOUD_WORKER_TOKEN not set — generate a sandbox credential on the grape WebUI, "
              "then use install-worker.sh --token <rta_...> --server <url> to install.", file=sys.stderr)
        sys.exit(1)
    # token 同步映射（升级脚本要带它重新安装自己）
    # [隐性依赖声明 2026-10-29] 此映射不只是升级链路需要——isolation 三处
    # （policy._fetch_skill_egress / network._WhitelistCache / bwrap 白名单刷新）
    # 读 RUNTIME_TOKEN 拉 /api/runtime/whitelist 与 skill-egress；d1e242cba 删除
    # key 文件兜底后，cloud_worker 走 bwrap 路径时此映射是 isolation 取 token
    # 的唯一通道。**不可单独回滚本映射**，否则 cloud_worker 的 bwrap 白名单静默断。
    os.environ.setdefault("RUNTIME_TOKEN", worker_key)

    # 启动闸门——上一进程已把该 token 判死（401/403 终态落盘）且 token
    # 未换 → 零 HTTP 退出（42）。cloud worker 的心跳/claim/任务执行 401 都发生在本
    # 进程，闸门缺席时 daemon/看门狗只会把同一条 401 再打一轮。
    from src.domains.runtime.engine.agent import _startup_credential_guard
    if _startup_credential_guard(worker_key):
        raise SystemExit(42)

    # 沙箱组件初始化（和 agent.py 一致）；失败必须 fail-closed，不能让
    # worker 在 Null policy / 无审计状态下继续接任务。
    _init_sandbox_components_or_raise()

    # Issue #7695: isolated runtime PID namespace / procfs consistency
    # self-check; shared gate (strict fail-fast / explicit degrade marker
    # handling lives in isolated_pidns.run_startup_gate).
    from src.domains.runtime.engine.isolated_pidns import run_startup_gate
    run_startup_gate(log)

    async def _probe_templates_engines(adapter, pcfg, tpl_list, device) -> tuple[list, int]:
        import asyncio as _aio
        import time as _time_mod
        import datetime as _datetime
        _max = int(os.environ.get("PROBE_TEMPLATES_MAX", "8"))
        # [负缓存 2026-11-04 用户设计] probe-state.json：已探测模板的结果与时间——
        # "确认无引擎"的模板不再重探（消掉对账缺口里'真无引擎模板永远差 1'的重试成本）。
        # 结构: {template_id: {engines: [...], probed_at: iso, ok: bool}}
        # 语义: ok=true 的模板本轮直接跳过（缓存命中）；ok=false（建箱失败等）不缓存
        # ——失败必须靠重试循环重探。缓存只增不改错；模板引擎变化时由"重装/重启"清缓存
        # （重装=全新探测语义，安装脚本保留 data/ 不清 etc/ 状态——用户可手删该文件强制全量重探）。
        # [W8/W10] 版本键 + TTL 两级失效都在 _load_probe_cache 里做：
        # 升级后旧模板引擎结果不可信（缺版本键/版本不一致整文件作废），热修不换戳
        # 由 PROBE_CACHE_TTL 单条超期兜底。作废只本次不用，不删文件。
        _cur_ver = _current_worker_version()
        _neg_cache, _cache_invalid_reason, _cache_pruned = _load_probe_cache(_cur_ver)
        if _cache_invalid_reason:
            log.info(f"[engine-probe] probe-cache invalidated: reason={_cache_invalid_reason}")
        _tid_list = [t for t in (tpl_list or []) if (t.get("template_id") or "").strip()]
        _cached_hits = [t for t in _tid_list
                        if _neg_cache.get((t.get("template_id") or "").strip(), {}).get("ok")]
        if _cached_hits:
            log.info(f"[engine-probe] negative cache hit: {len(_cached_hits)}/{len(_tid_list)} "
                     f"templates already probed OK, skipping them")
        _tid_list = [t for t in _tid_list
                     if not _neg_cache.get((t.get("template_id") or "").strip(), {}).get("ok")]
        _pre_cap = len(_tid_list)
        if _pre_cap > _max:
            log.warning(f"[engine-probe] template count {_pre_cap} > cap {_max} "
                         f"(PROBE_TEMPLATES_MAX) — probing first {_max} this round, rest "
                         f"deferred to the retry loop")
            _tid_list = _tid_list[:_max]
        _deferred = _pre_cap - len(_tid_list)
        tpl_list = _tid_list
        out = []
        _probe_failed = 0   # 建箱探测异常计数（不含无引擎的成功探测）
        _leak_watch: set = set()  # 本批触碰过的 sandbox_id（批末清扫验证）

        def _kill_probe_inst(inst, tid: str) -> None:
            """[Issue #6212 F3] 探针箱即建即杀（异常路径同样保证执行）。

            探测超时抛 ProbeEngineTimeout 时若不做 finally kill，原「扫描后 kill」
            分支会被异常跳过 → 探针箱泄漏。此 helper 在该 finally 中无条件跑完
            kill + 存活复核 + 批末清扫登记，语义与原内联块一致。
            """
            try:
                _killed = bool(inst.kill())
                # [2026-11-06 泄漏修复] kill 返回成功≠平台真终止——E2E 实证
                # DELETE 2xx 后箱仍 running（CubeMaster 侧吞掉）。kill 后
                # get_info 验证，仍存活则 connect+kill 重试至多 2 次。
                for _attempt in range(2):
                    if not _killed:
                        break
                    try:
                        _info = inst.get_info() if hasattr(inst, "get_info") else None
                        _alive = bool(_info) and (getattr(_info, "state", "") or "") not in (
                            "", "terminated", "killed")
                    except Exception:
                        _alive = False  # 404=已销毁（预期）
                    if not _alive:
                        break
                    log.warning(f"[engine-probe] probe sandbox still alive after kill "
                                f"(tpl={tid[:16]}), retry {_attempt + 1}/2")
                    _killed = bool(inst.kill())
                if _killed:
                    log.info(f"[engine-probe] probe sandbox killed (tpl={tid[:16]})")
                else:
                    log.warning(f"[engine-probe] probe sandbox kill FAILED (tpl={tid[:16]})")
            except Exception as _ke:
                log.warning(f"[engine-probe] probe sandbox kill error (tpl={tid[:16]}): {_ke}")
            # 兜底记录 sid——批末清扫用（kill 语义成功但平台未终止的箱）
            try:
                _leak_watch.add(getattr(inst, "sandbox_id", "") or "")
            except Exception as _lw_e:
                log.debug(f"[engine-probe] leak-watch add failed: {_lw_e}")

        _total = len([t for t in (tpl_list or []) if (t.get("template_id") or "").strip()])
        log.info(f"[engine-probe] start: {_total} templates, ~20-40s each (creates a "
                 f"temporary sandbox per template, kills it right after)")
        _done = 0
        for t in (tpl_list or []):
            _tid = (t.get("template_id") or "").strip()
            if not _tid:
                continue
            _done += 1
            _t0 = _time_mod.monotonic()
            log.info(f"[engine-probe] [{_done}/{_total}] creating sandbox for template "
                     f"{_tid[:24]} ...")

            def _probe_one(tid=_tid):
                # 借用 adapter 造 Provider（与 check-template/kill 同款构造）
                prov = adapter.build_provider(
                    audit=None, credential=None, seccomp=None, alert_engine=None,
                    config=dict(pcfg, template_id=tid))
                # [W6 探针箱纳账] purpose=probe：平台 metadata 打
                # grape_purpose=probe + TTL 300s / hard_deadline 900s，并在盘上账本
                # 落行——此前探针箱只进内存 _leak_watch set，worker 被杀就成无主残留
                # （生产观测窗口内建箱大头正是探测批，量级见 ledger.py 模块头）。kill 失败的探针箱随后由收割线程接住。
                inst = prov.create_sandbox(task_id=f"probe-{device[:12]}-{tid[:8]}",
                                           template_id=tid, purpose="probe")
                engines = []
                try:
                    with inst:   # __enter__ 建箱+初始化（失败自会 _do_kill 防泄漏）
                        # [F3] 探测因引擎级超时抛异常时，finally 仍执行
                        # kill——否则异常跳过原 kill 分支，探针箱泄漏。
                        try:
                            engines = adapter._probe_engines_shell(inst)
                        finally:
                            _kill_probe_inst(inst, tid)
                finally:
                    pass
                return engines

            # [批内 130597 退避 2026-11-10] kill 语义成功 ≠ 平台资源已回收（CubeMaster
            # destroy 是 lifecycle-manager 异步事件，秒级延迟）——串行探测批里
            # 「上一箱刚杀、配额未还、下一箱立即建」必撞平台容量错误码（某真机实证：4 模板批
            # 仅第 1 个过、其余 0s 瞬败）。对 130597 建箱异常做批内退避重试
            # （3s/8s/15s，PROBE_RESOURCE_RETRIES 可调），等资源回收窗口；
            # 仍败才计失败交给大循环（600s 退避）。
            _res_max = int(os.environ.get("PROBE_RESOURCE_RETRIES", "3"))
            _res_backoffs = [3, 8, 15]
            _engines = None
            for _res_attempt in range(_res_max + 1):
                try:
                    _engines = await _aio.to_thread(_probe_one)
                    break
                except Exception as _pe:
                    if _res_attempt >= _res_max or "130597" not in str(_pe):
                        _dt = _time_mod.monotonic() - _t0
                        log.warning(f"[engine-probe] [{_done}/{_total}] template {_tid[:24]} probe "
                                    f"failed ({_dt:.0f}s): {_pe}")
                        _engines = None
                        _probe_failed += 1
                        break
                    _bo = _res_backoffs[min(_res_attempt, len(_res_backoffs) - 1)]
                    log.warning(f"[engine-probe] [{_done}/{_total}] 130597 resource busy "
                                f"(tpl={_tid[:16]}), backoff {_bo}s, retry {_res_attempt + 1}/{_res_max}")
                    await _aio.sleep(_bo)
            if _engines is not None:
                _dt = _time_mod.monotonic() - _t0
                if _engines:
                    out.append({"template_id": _tid, "engines": _engines})
                    log.info(f"[engine-probe] [{_done}/{_total}] {pcfg.get('name', '?')} template "
                             f"{_tid[:24]}: {[e['engine'] for e in _engines]} ({_dt:.0f}s)")
                else:
                    # [2026-11-20] 探测成功但无引擎——进结果列表（engines=[]）：
                    # 上报给服务端（空 engines 不落 binding、模板照常登记）+
                    # 写负缓存 ok=true（下轮看护模式不再建箱重探）。
                    out.append({"template_id": _tid, "engines": []})
                    log.info(f"[engine-probe] [{_done}/{_total}] {pcfg.get('name', '?')} template "
                             f"{_tid[:24]}: no engines ({_dt:.0f}s)")
        # [批末清扫 2026-11-06] 本批触碰过的箱逐个验证：仍存活→connect+kill（最多 3 轮）。
        # 原因：SDK DELETE 返回成功但平台未终止（E2E 实证 07f12ca5 "killed" 日志后仍 running），
        # 泄漏箱累积吃满平台配额后全部建箱 130597。
        if _leak_watch:
            try:
                from cubesandbox.sandbox import Sandbox as _Sb, Config as _Cfg
                _cfg = _Cfg(api_url=(pcfg.get("api_url") or pcfg.get("endpoint") or ""),
                            api_key=pcfg.get("api_key", ""))
                for _round in range(3):
                    _alive = []
                    _items = _Sb.list(_cfg)
                    _items = _items if isinstance(_items, list) else _items.get("sandboxes") or []
                    _sid_state = {}
                    for _d in _items:
                        _sid_state[_d.get("sandboxID") or _d.get("sandbox_id") or ""] = _d
                    for _sid in _leak_watch:
                        if _sid and _sid in _sid_state:
                            try:
                                _Sb.connect(_sid, config=_cfg).kill()
                                _alive.append(_sid)
                            except Exception as _sk_e:
                                # connect 404=已销毁；其余（网络抖动）留痕后继续扫
                                log.debug(f"[engine-probe] sweep kill {_sid} failed: {_sk_e}")
                    if not _alive:
                        break
                    _leak_watch = set(_alive)
                    _time_mod.sleep(2)
                if _alive:
                    log.error(f"[engine-probe] batch sweep: {len(_alive)} "
                              f"probe sandbox(s) still alive after 3 sweep rounds: {sorted(_alive)}")
                else:
                    log.info("[engine-probe] batch sweep: all probe sandboxes terminated")
            except Exception as _se:
                log.warning(f"[engine-probe] batch sweep failed: {_se}")

        # [负缓存] 探测完成的模板（无论有引擎/无引擎）写缓存 ok=true——下轮直接跳过
        # （结果并入返回列表，服务端 binding 不缺）。失败模板不写（ok=false 等价不写，
        # 重试循环下轮重探）。
        try:
            os.makedirs(_cred_state_dir(), exist_ok=True)
            _new = dict(_neg_cache)
            _probed_at = _datetime.datetime.now(_datetime.timezone.utc).isoformat()
            for entry in out:
                # 只缓存本轮**真实建箱探测**出的结果；缓存命中并入的 entries
                # （source=cache）不覆盖原 probed_at——否则 TTL 永远被刷新、永不过期。
                if any(e.get("source") == "cache" for e in entry.get("engines", []) or []):
                    continue
                _new[entry["template_id"]] = {
                    "engines": [e.get("engine") for e in entry.get("engines", [])],
                    "probed_at": _probed_at,
                    "ok": True,
                }
            with open(_probe_state_json_path(), "w") as f:
                # [W8] 版本键：升级/换包后旧模板引擎结果不可信，
                # 读段据此整文件作废（只作废不删文件）。
                # [QA-O1] 本机版本读空时沿用旧版本键，避免写空导致下次启动整文件作废。
                _write_ver = _probe_cache_write_version(_cur_ver)
                json.dump({"worker_version": _write_ver, "templates": _new}, f,
                          ensure_ascii=False, indent=1)
            log.info(f"[engine-probe] probe-cache written: version={_write_ver or '(empty)'} "
                     f"entries={len(_new)} ttl={_probe_cache_ttl()}s")
        except Exception as _ce:
            log.warning(f"[engine-probe] negative cache write failed: {_ce}")
        # 缓存命中的模板：把已知结果并入返回（探测跳过但上报不缺）
        for t in _cached_hits:
            _tid = (t.get("template_id") or "").strip()
            _hit = _neg_cache.get(_tid, {})
            out.append({"template_id": _tid,
                        "engines": [{"engine": e, "version": "", "source": "cache"}
                                    for e in (_hit.get("engines") or [])]})
        log.info(f"[engine-probe] done: {len(out)}/{_total} templates probed OK this round, "
                 f"{_probe_failed + _deferred} pending (failed/deferred)")
        return out, _probe_failed + _deferred

    from src.domains.runtime.engine.agent import _clear_credential_terminal, _note_credential_invalid
    from src.domains.runtime.engine.client import CredentialRevokedError, RuntimeClient

    async def _amain() -> int:
        client = RuntimeClient(config["server_url"], worker_key)
        from src.domains.runtime.engine import os_adapter as _os_adapter
        device = config["device_name"] or _os_adapter.hostname()
        # Command/Registry：维护型 job_type 集中注册一次，分派只查表。
        _job_registry = _build_worker_job_registry(_WorkerJobHandlers(client, device))

        try:
            templates = await client.get_templates()
        except CredentialRevokedError as _revoked:
            # 重启后的第一个请求就是这里：401 说明凭据已吊销。先落终态（下次拉起由
            # 启动闸门零 HTTP 拦下），再退役 unit（Restart=on-failure 不再复活）。
            log.error(f"credential revoked while fetching sandbox-templates: {_revoked}")
            _note_credential_invalid(client, device, [],
                                     reason=f"401 on startup templates ({_revoked})")
            _retire_revoked_credential(str(_revoked))
            return 1
        except Exception as e:
            log.error(f"Failed to fetch sandbox-templates on startup: {e}")
        # [对接优先 2026-10-30 用户裁定] 空模板/空引擎不再拒启——安装成功的语义
        # list' 链路已多次验证)。原 exit_code=2/3 把配置步骤顺序错当安装失败,
        # 把用户堵死在重装循环(某真机连续三凭据 9/10 实证)。
            return 4

        runtimes = _expand_templates(templates or [])
        if not runtimes:
            log.info("No engines yet (no templates / no engine bindings) — started with empty engine list. "
                     "Bind engines on the grape WebUI (platform detail page); they will register within ~60s "
                     "via the template refresh loop.")

        try:
            ids, probe_url = await client.register(
                runtimes, device_name=device,
                cli_version="cloud-worker-1.0",
                provider="",
            )
        except CredentialRevokedError as _revoked:
            # 注册被 401 拒绝 = 凭据吊销；先落终态再退役，然后退出。
            _note_credential_invalid(client, device, runtimes,
                                     reason=f"401 on startup register ({_revoked})")
            log.error(f"register rejected with a revoked credential: {_revoked}")
            _retire_revoked_credential(str(_revoked))
            return 1
        if not ids:
            # [对接优先] 空引擎列表的 register 返回空 ids 也放行(引擎列表本来就空,
            # 服务端没有 rid 可分配)——服务连通即对接成功
            if not runtimes:
                log.info("Registered with empty engine list (no engines bound yet)")
                ids = []
            else:
                log.error("Register failed (check key file / server URL) (exit_code=4)")
                return 4

        # 注册成功 = 服务端认可当前 token ——清除历史终态（终态只对
        # 被拒绝的 token 有效，换 token / 服务端误判撤销时由此自愈）。
        _clear_credential_terminal()

        # _expand_templates 已按 cubesandbox 优先排序，ids 顺序与 runtimes 一致
        # 初始化 _refresh_templates 的缓存——避免首次心跳刷新全量重复注册

        _refresh_templates._last_runtimes = runtimes
        _refresh_templates._last_hash = hashlib.md5(
            json.dumps(sorted(runtimes, key=lambda r: r.get("name", "")), sort_keys=True).encode()
        ).hexdigest()

        # rid → 引擎实例名（复审 Required：按回包 name 配对，避免部分非法 id 时
        # ids 比 runtimes 短导致 zip 错位；与 _refresh_templates / agent 启动路径同口径）
        engine_by_rid = _startup_engine_by_rid(client, ids, runtimes, device)
        log.info(f"cloud_worker registered: {ids} -> {config['server_url']}, "
                 f"engines={list(engine_by_rid.values())}, "
                 f"provider={config['provider']}, "
                 f"poll={config['poll_interval']}s heartbeat={config['heartbeat_interval']}s")

        for rid in ids:
            await client.recover_orphans(rid)
        # [探测重试 2026-11-04] 上报+探测提为可重入函数：启动注册后跑一次；
        # 有模板探测失败（130597 资源不足等）→ _template_refresh_loop 每轮 60s 重跑，
        # 直到全成功——修复"启动探测失败后 10min 健康线程不覆盖模板探测、binding
        # 永缺"缺口（某真机实例 22 实证：全天仅启动一次探测批）。返回失败计数。
        # [W9 串行化] 探测批互斥：retry 循环与（将来的）其它唤醒源
        # 可能同时触发，无锁会让同一批模板被建箱两次——平台配额双耗 + 泄漏箱翻倍。
        _probe_once_lock = asyncio.Lock()

        # [证据刷新] probe 证据年龄锚点：服务端只在**上报里携带了引擎**时才
        # 写 probe_last（见 sandbox-provider-report），因此这里只在「本轮上报成功且至少
        # 一个模板探出引擎」时刷新。全轮零证据 = 沙箱平台建不了箱（130597 资源耗尽等）
        # → 证据年龄持续增长，重试节拍被压到 PROBE_EVIDENCE_REFRESH_SECONDS 内，平台恢复
        # 后 ≤300s 就能产生新证据（10 分钟自愈验收）。锚点必须在函数定义前就位。
        _evidence_anchor = {"ts": time.monotonic()}

        async def _report_providers_once() -> int:
            async with _probe_once_lock:
                return await _report_providers_once_locked()

        async def _report_providers_once_locked() -> int:
            _failed = 0
            _prov_cfgs = {}
            try:
                _prov_cfgs = await client.get_provider_configs()
            except Exception as _pe:
                log.warning(f"provider configs fetch for report failed: {_pe}")
                return 1
            for _pcfg in (_prov_cfgs or {}).values():
                # normalize_db_config 后字段名为 api_url（不是 endpoint）——某真机 worker 实测
                # 因读错字段静默跳过扫描（无日志无上报），此处两个键名都兜住
                _p_endpoint = (_pcfg.get("api_url") or _pcfg.get("endpoint") or "").strip()
                if not _p_endpoint:
                    _failed += 1
                    continue
                _tpl_list = []
                _adapter = None
                try:
                    from src.domains.runtime.agents.sandbox.backends import get_adapter
                    _adapter = get_adapter(_pcfg.get("platform", ""))
                    if _adapter and hasattr(_adapter, "list_templates"):
                        _tpl_scan = _adapter.list_templates({
                            "api_url": _p_endpoint,
                            "api_key": _pcfg.get("api_key", ""),
                            **({"gateway_ip": (_pcfg.get("extra_config") or {}).get("gateway_ip")} if (_pcfg.get("extra_config") or {}).get("gateway_ip") else {}),
                            **({"gateway_url": (_pcfg.get("extra_config") or {}).get("gateway_url")} if (_pcfg.get("extra_config") or {}).get("gateway_url") else {}),
                        })
                        if _tpl_scan is None:
                            # [510622678 语义] SDK 未装 → 平台不支持扫描 → 跳过该 Provider
                            # （而非上报空模板——空列表会被当"平台无模板"登记）
                            log.info(f"platform '{_pcfg.get('platform')}' SDK not installed, skip template scan")
                            continue
                        _tpl_list = _tpl_scan
                except Exception as _te:
                    log.warning(f"platform template scan for report failed: {_te}")
                    # [平台不可达 2026-11-10 用户裁定] 扫描失败必须计入 pending——
                    # 否则重试循环退出后平台恢复也永不再扫（binding 永缺到 worker 重启）。
                    # 模板列表为空时探测批自然不跑（无箱可建）——「连不上就不探测」
                    # 语义由此达成，只保留轻量 list_templates 重试。
                    _failed += 1
                # [引擎探测 spec] 建箱层全量探测：每模板建箱 → 白名单 --version → kill（即建即杀）
                # 前提: adapter 声明 probe_engines 能力（声明与实现同步由
                # test_manifest_capability_impl 契约测试保证）
                # [对账改精确计数 2026-11-20 用户裁定] 探测函数返回 (结果, 失败计数)：
                # 失败=建箱异常+截断未探；无引擎模板探完即成功（engines=[] 进结果并
                # 写负缓存 ok=true）——不再用"扫描数-有引擎数"差值对账（真无引擎模板
                # 永远差 1 → 重试循环永不停 → 每 1800s 白探一轮建箱）。
                _tpl_engines: list = []
                # P0（2026-12-15）：默认不再自动全量探测。自动探测会在 worker 启动时
                # 对每个模板各建一个沙箱，容易把平台容量打满（Cube 130597 no more resource）。
                # 需要自动探测时显式 CLOUD_WORKER_AUTO_TEMPLATE_PROBE=1；页面手动 Probe 仍可用。
                _auto_probe = _auto_template_probe_enabled()
                if _auto_probe and _adapter and "probe_engines" in getattr(_adapter, "MANIFEST", {}).get("capabilities", []):
                    _tpl_engines, _probe_failed_cnt = await _probe_templates_engines(
                        _adapter, _pcfg, _tpl_list, device)
                    _failed += _probe_failed_cnt
                elif not _auto_probe and _tpl_list:
                    log.info("[engine-probe] auto probe disabled; templates reported without engines")
                try:
                    _rep = await client.sandbox_provider_report(
                        platform=_pcfg.get("platform", ""),
                        device_name=device,
                        templates=[{"template_id": t.get("template_id", ""),
                                    "alias": t.get("name", ""),
                                    "status": str(t.get("status") or "ready"),
                                    "description": t.get("description", "")}
                                   for t in _tpl_list
                                   if t.get("template_id")],
                        template_engines=_tpl_engines,
                    )
                    if _rep and _rep.get("status", "ok") == "ok":
                        # user/repo scope：服务端要求首次自助探测；global 不自动探测。
                        # [P0 2026-12-18] 服务端 auto_probe 只代表「允许自助探测」，
                        # 不得覆盖本机 env 闸：此前这条分支绕过开关，重启后仍全量建探针箱。
                        if _auto_probe and _rep.get("auto_probe") and not _tpl_engines:
                            try:
                                _tpl_engines, _auto_failed = await _probe_templates_engines(
                                    _adapter, _pcfg, _tpl_list, device)
                                _failed += _auto_failed
                                if _tpl_engines:
                                    await client.sandbox_provider_report(
                                        platform=_pcfg.get("platform", ""),
                                        device_name=device,
                                        templates=[],
                                        template_engines=_tpl_engines,
                                    )
                                    log.info(f"user provisioning probe reported: "
                                             f"engines={len(_tpl_engines)}")
                            except Exception as _upe:
                                log.warning(f"user provisioning probe failed: {_upe}")
                        log.info(f"sandbox provider reported: provider_id={_rep.get('provider_id', '')} "
                                 f"templates={_rep.get('templates_upserted', 0)} "
                                 f"engines_detected={_rep.get('engines_detected', 0)}")
                        if any(_te.get("engines") for _te in (_tpl_engines or [])
                               if isinstance(_te, dict)):
                            _evidence_anchor["ts"] = time.monotonic()
                    else:
                        # The client swallows 5xx/timeout into an empty dict, so this used
                        # to log "reported: templates=0" as if it had worked while the
                        # platform stored nothing and no retry was scheduled. Count an
                        # empty response as pending so _probe_retry_loop re-reports with
                        # backoff until the data really lands.
                        log.warning("sandbox provider report did not succeed (empty or "
                                    "non-ok response), counted as pending: "
                                    f"templates={len(_tpl_list)} engines={len(_tpl_engines)}")
                        _failed += 1
                except Exception as _re:
                    log.warning(f"sandbox provider report failed: {_re}")
                    _failed += 1
            return _failed

        # [W9 启动去同步探测] 此前这里 await 一轮完整探测批（单模板建箱
        # 20-40s × 单批最多 8 → 每次重启 3-5 分钟不可领取任务，dispatched 任务回炉、
        # 心跳判死）。现改为**不阻塞**：探测批整体交给下面的 _probe_retry_loop，
        # 其首轮立即执行（不再先 sleep 120s），注册完成即可领取任务。
        _probe_fail_count = 0

        # [探测重试 2026-11-04] 失败重试任务：上轮有模板探测失败（130597 资源不足等）
        # → 每 120s 重跑（指数退避），全成功转入看护模式。幂等性：detected
        # binding 三元组 UPSERT + 模板登记幂等——重跑无副作用。修复"启动探测失败后
        # binding 永缺"缺口（某真机实例 22 实证）。
        # [退避加大 2026-11-10 用户裁定] 封顶 600s → 1800s（PROBE_RETRY_MAX_BACKOFF 可调），
        # 且连续 3 轮无进展（pending 不降——平台资源持续不足/不可达）直接跳到封顶，
        # 消掉对平台每 10 分钟一轮的无效冲击；有进展（部分模板探成）时保持指数节奏，
        # 短间隔快速收敛。

        # [新模板看护 2026-11-20 用户裁定] 全成功后循环不再退出——转入看护模式，由
        # 60s _template_refresh_loop 顺路做轻量 list_templates 扫描，发现平台侧模板
        # id 集合变化 → set config["probe_watch_trigger"] 事件唤醒本循环重跑
        # _report_providers_once（负缓存挡住已探模板，只建箱探测新增 id）。事件等待
        # 带 PROBE_WATCH_INTERVAL（默认 600s）超时兜底——refresh 循环扫描自身失败
        # （平台不可达等）不丢发现机会。修复「重试循环退出后新模板永不被自动发现、
        # 只能重启 worker」缺口（此前唯一的自动发现机制是'真无引擎模板永远差 1'的
        # 病态重试，本批已消）。

        # [证据刷新 SLA] 上面 2026-11-10 的 1800s 封顶解决的是「非证据阻塞
        # 的重试别高频建箱」。但 probe 证据（probe_last）一旦过期，引擎就被判死排除派发，
        # 平台恢复后的下一次成功探测若还要等 1800s， 验收「恢复后 10 分钟内
        # 自愈」直接不成立（旧节拍最坏 ≈30 分钟）。故：**证据过期时**本轮退避压到
        # probe_evidence_refresh_seconds()（默认且硬上限 300s），证据仍在 TTL 内时保留
        # 指数退避与 1800s 封顶（截断模板/单次上报失败这类非证据阻塞的重试照旧）。
        # TTL / 刷新上限统一由 sandbox_resource 单一入口读取，health_scorer 同源。
        from src.domains.runtime.engine.sandbox_resource import (
            PROBE_EVIDENCE_TTL_SECONDS as _probe_evidence_ttl,
            probe_evidence_refresh_seconds as _probe_refresh_seconds,
        )
        _probe_max_backoff = int(os.environ.get("PROBE_RETRY_MAX_BACKOFF", "1800"))
        _probe_evidence_refresh = _probe_refresh_seconds()
        # 默认 600s <undecided: 需模板变更到达间隔分布测量定兜底周期>
        # 看护态同样不允许超过证据刷新上限：稳态下（负缓存挡住已探模板）一轮只做
        # list_templates，600s 兜底会让新证据的年龄顶到 TTL 边缘。
        _probe_watch_interval = min(
            int(os.environ.get("PROBE_WATCH_INTERVAL", "600")), _probe_evidence_refresh)
        _watch_evt: asyncio.Event = config.setdefault("probe_watch_trigger", asyncio.Event())
        async def _probe_retry_loop():
            # 探测失败重试起始退避（临时默认，env 可覆盖，登记于 issue-4453 spec §5）
            # <undecided: 需探测失败率×平台负载测量>
            try:
                _backoff = max(1, int(os.environ.get("PROBE_RETRY_BASE_BACKOFF_S", "120")))
            except Exception:  # noqa: BLE001 - 脏值按默认
                _backoff = 120
            _pending = _probe_fail_count
            _last_pending = None
            _stall_rounds = 0
            _first_round = True
            while True:
                # [W9] 首轮立即跑（此前 before 任何判断先 sleep 120s /
                # 或等看护超时 600s——启动探测被推迟近 10 分钟，binding 长时间缺失）。
                if not _first_round:
                    if _pending:
                        await asyncio.sleep(_backoff)
                    else:
                        # 看护模式：等 refresh 循环的模板变更事件（60s 扫描发现新模板即刻
                        # 触发）；超时兜底重跑一轮，防 refresh 扫描链路自身故障漏检。
                        try:
                            await asyncio.wait_for(_watch_evt.wait(),
                                                   timeout=_probe_watch_interval)
                        except asyncio.TimeoutError as _to_e:
                            # 看护超时属正常节拍（refresh 未发现新模板）：留痕而非静默
                            log.debug(f"[engine-probe] watch wait timed out: {_to_e}")
                        _watch_evt.clear()
                _first_round = False
                _pending = await _report_providers_once()
                if _pending:
                    if _last_pending is not None and _pending >= _last_pending:
                        _stall_rounds += 1
                    else:
                        _stall_rounds = 0
                    _last_pending = _pending
                    if _stall_rounds >= 3:
                        _backoff = _probe_max_backoff
                    else:
                        _backoff = min(_backoff * 2, _probe_max_backoff)
                    # [] 证据过期 → 压到 ≤300s（10 分钟自愈 SLA）
                    _evidence_age = time.monotonic() - _evidence_anchor["ts"]
                    _capped = probe_retry_wait(
                        pending=_pending, backoff=_backoff,
                        evidence_age=_evidence_age,
                        evidence_ttl=_probe_evidence_ttl,
                        evidence_refresh=_probe_evidence_refresh)
                    if _capped < _backoff:
                        log.info(f"[engine-probe] probe evidence expired "
                                 f"({_evidence_age:.0f}s > {_probe_evidence_ttl}s): "
                                 f"accelerating retry {_backoff}s -> {_capped}s "
                                 f"(recovery SLA)")
                        _backoff = _capped
                    log.info(f"[engine-probe] retry scheduled: {_pending} pending item(s) "
                             f"(unprobed templates or failed reports), next retry in {_backoff}s"
                             + (f" (stalled {_stall_rounds} rounds, max backoff)" if _stall_rounds >= 3 else ""))
                else:
                    _backoff = 120
                    _stall_rounds = 0
                    _last_pending = None
                    log.info(f"[engine-probe] all pending cleared; watching for new "
                             f"templates via refresh-loop scan (event-triggered, "
                             f"{_probe_watch_interval}s timeout fallback)")

        asyncio.create_task(_probe_retry_loop())

        provider_configs = await _fetch_provider_configs(client)
        try:
            from src.domains.runtime.agents.sandbox import sandbox_manager as _sm
            _sm.set_provider_configs(provider_configs)
        except Exception as e:
            log.warning(f"Failed to inject provider configs to sandbox_manager: {e}")

        try:
            await _whoami_follow_and_guard(client)
        except RuntimeError as _ge:
            log.error(f"startup guard failed: {_ge}")
            import sys as _sys
            _sys.exit(1)
        except Exception as _we:
            log.warning(f"startup whoami follow failed: {_we}")

        # [W5 启动对账] 账本 × 平台差集，**只报告不自动杀**：账本有平台无 →
        # 置 lost 结案；平台有账本无且 grape_owner=本实例 → 按 grape_purpose 分列计数留痕。
        # 必须在领取任务之前跑（否则对账会把本进程刚建的箱算成「平台有账本无」）。
        try:
            await _reconcile_sandboxes_on_startup(provider_configs, device)
        except Exception as _rce:
            log.warning(f"startup reconcile failed (non-fatal): {_rce}")

        # [W4 收割循环] 60s 一轮：平台还活着、本实例建的、已不续租的箱杀掉。
        # 取代此前「kill 失败 3 次 → leaving to idle reaper」把箱永久丢给一个**不存在**
        # 的收割者的行为（那是现网残留箱的主因之一）。
        asyncio.create_task(_sandbox_sweep_loop(provider_configs, device))
        # desired/observed 读模型：周期平台全量对账上报（只观测，不 kill）
        asyncio.create_task(_periodic_observe_loop(provider_configs, client, device))

        # Worker-executed admin jobs (pull/claim/report). Deliberately separate from
        # the disabled startup auto-probe: only claims explicit admin jobs. The
        # control plane never executes them (doc §10.23).
        _PROBE_STATE_REPORT_TIMEOUT = 15.0

        def _run_one_probe_job(adapter, pcfg, template_ref: str, job_id: str, _loop=None) -> list:
            # 台账回执（created/running/killed 三类上报至少要有一条被控制面接受）：
            # 这是「Probe 不能台账缺失还 succeeded」的数据面判据。探针的建箱发生在
            # ``asyncio.to_thread`` 线程里，因此这里可以阻塞等 HTTP 回执——不会卡事件循环。
            _state_report = {"ok": False, "sandbox_id": "", "error": ""}

            def _probe_reporter(*, state, sandbox_id="", provider="", provider_id=0, **_kw):
                try:
                    from src.domains.runtime.agents.sandbox.backends.api import coerce_provider_id
                    _sid = str(sandbox_id or "")
                    if not _sid:
                        raise RuntimeError("state report carries no provider sandbox id")
                    if _loop is None or _loop.is_closed():
                        raise RuntimeError("worker event loop unavailable for state report")
                    try:
                        if asyncio.get_running_loop() is _loop:
                            raise RuntimeError("state reporter must run off the worker loop")
                    except RuntimeError as _rle:
                        if "off the worker loop" in str(_rle):
                            raise
                    _fut = asyncio.run_coroutine_threadsafe(
                        client.report_probe_sandbox_status(
                            job_id, issue_id="", repo_key="",
                            sandbox_id=_sid, state=state,
                            provider=provider, provider_id=coerce_provider_id(provider_id),
                            # [P1 2026-12-19] probe 回填必须带平台模板引用，避免空模板行。
                            template_id=str(template_ref or ""),
                            desired_state=state),
                        _loop)
                    try:
                        _res = _fut.result(timeout=_PROBE_STATE_REPORT_TIMEOUT)
                    except Exception:
                        _fut.cancel()
                        raise
                    # None = 未确认落库（重试耗尽/业务体非 ok）；{} = killed 去重命中，
                    # 说明更早一次上报已经落过账，同样算有回执。
                    if _res is None:
                        raise RuntimeError("sandbox-status rejected by control plane")
                    _state_report["ok"] = True
                    _state_report["sandbox_id"] = _sid
                    return _res
                except Exception as _re:  # noqa: BLE001 - 上报失败必须留痕并阻断假成功
                    _state_report["error"] = str(_re)
                    log.warning(f"[probe-job] {job_id} state report failed "
                                f"(state={state} sandbox={sandbox_id or '-'}): {_re}")
                    return None

            def _require_ledger_evidence() -> None:
                if _state_report["ok"] and _state_report["sandbox_id"]:
                    return
                raise RuntimeError(
                    "probe ledger missing: sandbox-status for probe job "
                    f"{job_id} was not accepted"
                    + (f" ({_state_report['error']})" if _state_report["error"] else ""))
            prov = adapter.build_provider(
                audit=None, credential=None, seccomp=None, alert_engine=None,
                config=dict(pcfg, template_id=template_ref))
            # Probe 是 job 不是 task：不把 ``probe:<job_id>`` 当 task 身份写进平台
            # metadata/本地账本，否则周期 observe 会把假 task_id 倒灌回服务端台账。
            inst = prov.create_sandbox(
                task_id="",
                template_id=template_ref, purpose="probe",
                state_reporter=_probe_reporter)
            try:
                if hasattr(inst, "__enter__"):
                    with inst:
                        _require_ledger_evidence()
                        return adapter._probe_engines_shell(inst) or []
                _require_ledger_evidence()
                return adapter._probe_engines_shell(inst) or []
            finally:
                # DevBox 的 created-handle.kill() 实测会返回 False（SDK 句柄语义），
                # 探针清理必须回落到 adapter.kill_sandbox（connect+DELETE 的真实路径），
                # 否则箱永久泄漏、台账停在 running。
                _sid = ""
                try:
                    _sid = str(getattr(inst, "sandbox_id", "") or "")
                except Exception:
                    _sid = ""
                _killed = False
                try:
                    _killed = bool(inst.kill())
                except Exception as _ke:
                    log.warning(f"[probe-job] {job_id} kill failed: {_ke}")
                if not _killed and _sid:
                    try:
                        _killed = bool(adapter.kill_sandbox(pcfg, _sid))
                    except Exception as _ke2:
                        log.warning(f"[probe-job] {job_id} fallback kill failed: {_ke2}")
                    if _killed:
                        # handle.kill() 失败时会报 running；补一条 killed 让台账进终态。
                        _probe_reporter(
                            state="killed", sandbox_id=_sid,
                            provider=str(pcfg.get("platform") or ""),
                            provider_id=pcfg.get("provider_id") or 0)
                    else:
                        log.warning(f"[probe-job] {job_id} sandbox {_sid} still running "
                                    f"after kill attempts")

        async def _probe_heartbeat(job_id: str, worker_name: str, trace_id: str = ""):
            while True:
                await asyncio.sleep(60)
                try:
                    await client.heartbeat_probe_job(job_id, worker_name=worker_name)
                except Exception as _he:
                    log.warning(f"[probe-job] {job_id} heartbeat failed "
                                f"trace_id={trace_id or '-'}: {_he}")

        async def _report_outbox_entry(rec: dict) -> bool:
            try:
                res = await client.report_probe_job(
                    str(rec.get("job_id") or ""),
                    provider_id=str(rec.get("provider_id") or ""),
                    status=str(rec.get("status") or "failed"),
                    engines=rec.get("engines") or [],
                    error=str(rec.get("error") or "")[:500],
                    worker_name=str(rec.get("worker_name") or ""),
                    result=rec.get("result") or {})
                if res and res.get("job_id"):
                    _probe_outbox_ack(str(rec.get("job_id") or ""))
                    return True
            except Exception as e:  # noqa: BLE001
                log.warning(f"[probe-job] outbox report failed "
                            f"trace_id={rec.get('trace_id') or '-'}: {e}")
            rec["attempts"] = int(rec.get("attempts") or 0) + 1
            if rec["attempts"] >= _PROBE_OUTBOX_MAX_ATTEMPTS:
                log.error(f"[probe-job] outbox drop after {rec['attempts']} attempts: "
                          f"job={rec.get('job_id')} trace_id={rec.get('trace_id') or '-'} "
                          f"error={rec.get('error')}")
                _probe_outbox_ack(str(rec.get("job_id") or ""))
            else:
                _probe_outbox_put(rec)
            return False

        async def _drain_probe_outbox() -> None:
            for rec in _probe_outbox_read():
                await _report_outbox_entry(rec)

        async def _report_probe_result(job_id: str, provider_id: str, status: str,
                                       engines: list, error: str, worker_name: str,
                                       result: dict | None = None,
                                       trace_id: str = "",
                                       traceparent: str = "") -> None:
            # A13：把 Worker 执行 span 的 W3C traceparent 随结果回报给 mgmt，
            # report span 据此挂到 Worker 执行之下（同一 trace 的完整链路）。
            _result = dict(result or {})
            if traceparent:
                _result["_traceparent"] = str(traceparent)
            rec = {"job_id": job_id, "provider_id": provider_id, "status": status,
                   "engines": engines or [], "error": (error or "")[:500],
                   "result": _result, "worker_name": worker_name, "attempts": 0,
                   "trace_id": trace_id,
                   "created_at": __import__("datetime").datetime.now(
                       __import__("datetime").timezone.utc).isoformat()}
            _probe_outbox_put(rec)
            await _report_outbox_entry(rec)

        async def _run_worker_maintenance(pcfg: dict, job_type: str,
                                          template_ref: str = "",
                                          payload: dict | None = None) -> dict:
            # 分派只查表（Command/Registry）：未注册 job_type 明确失败，不再 if 链。
            return await _dispatch_worker_job(
                _job_registry, pcfg, job_type, template_ref, payload)

        async def _probe_job_loop():
            from src.domains.runtime.agents.sandbox.backends import get_adapter
            while True:
                try:
                    await _drain_probe_outbox()
                    _platforms = []
                    for _pc in list((_provider_configs or {}).values()):
                        _pf = str((_pc or {}).get("platform") or "")
                        if _pf and _pf not in _platforms and get_adapter(_pf) is not None:
                            _platforms.append(_pf)
                    _worker_name = f"worker:{device}"[:191]
                    # 能力协商（文档 §10.23）：显式声明本 Worker 能执行的 job_type，
                    # 服务端按 capability + worker_version 过滤，不投递不会执行的任务。
                    job = await client.claim_probe_job(
                        platforms=_platforms,
                        worker_version=_current_worker_version(),
                        worker_name=_worker_name,
                        capabilities={"job_types": list(_WORKER_JOB_CAPABILITIES)},
                        limit=1)
                    if not job:
                        await asyncio.sleep(5)
                        continue
                    job_id = str(job.get("job_id") or "")
                    provider_id = str(job.get("provider_id") or "")
                    template_ref = str(job.get("template_ref") or "")
                    # A13：claim 返回的 payload 原样保留 _trace_id；缺失（旧 job）记 "-"。
                    _job_payload = job.get("payload")
                    _trace_id = (str((_job_payload or {}).get("_trace_id") or "")
                                 if isinstance(_job_payload, dict) else "")
                    log.info(f"[probe-job] {job_id} claimed type={job.get('job_type') or 'probe'} "
                             f"provider={provider_id} trace_id={_trace_id or '-'}")
                    pcfg = (_provider_configs.get(provider_id)
                            or _provider_configs.get(int(provider_id) if provider_id.isdigit() else 0)
                            or {})
                    _job_type = str(job.get("job_type") or "probe").lower()
                    adapter = get_adapter(str(pcfg.get("platform") or ""))
                    if (not pcfg or adapter is None
                            or not hasattr(adapter, "build_provider")):
                        await _report_probe_result(
                            job_id, provider_id, "failed", [],
                            "provider config/adapter unavailable on worker", _worker_name,
                            trace_id=_trace_id)
                        continue
                    # A13：一次 Worker job 执行 = 一条 span（父上下文来自 claim 回写的
                    # payload traceparent）+ Pyroscope 低基数标签（provider_id/job_type）；
                    # 未配置 OTel/Pyroscope 时两者都是零开销 no-op。
                    from src.kernel.otel import current_trace_id, feature_span, traceparent_header
                    from src.kernel.profiling import worker_job_profile
                    _payload_tp = (str((_job_payload or {}).get("_traceparent") or "")
                                   if isinstance(_job_payload, dict) else "")
                    _job_span = feature_span("worker_job.execute", {
                        "feature": "worker_job", "operation": "execute",
                        "provider_id": provider_id, "job_type": _job_type,
                        "job_id": job_id, "trace_id": _trace_id},
                        traceparent=_payload_tp)
                    with _job_span as _span, worker_job_profile(provider_id, _job_type):
                        _hb = asyncio.create_task(
                            _probe_heartbeat(job_id, _worker_name, _trace_id))
                        _span_tid = current_trace_id(_span)
                        if _span_tid:
                            _trace_id = _span_tid
                        try:
                            if _span is not None and _span.is_recording():
                                _span.set_attribute("trace_id", _trace_id)
                        except Exception as _span_err:  # noqa: BLE001 — 埋点失败不阻断 job
                            log.warning(f"trace_id span attribute failed: {_span_err}")
                        _job_tp = traceparent_header(_span)
                        try:
                            if _job_type in _job_registry:
                                _res = await _run_worker_maintenance(
                                    pcfg, _job_type, template_ref,
                                    job.get("payload") or {})
                                await _report_probe_result(
                                    job_id, provider_id, "succeeded", [], "",
                                    _worker_name, _res, trace_id=_trace_id,
                                    traceparent=_job_tp)
                                log.info(f"[probe-job] {job_id} {_job_type} succeeded "
                                         f"provider={provider_id} trace_id={_trace_id or '-'}")
                                continue
                            if _job_type != "probe":
                                # 未注册且非 probe：显式失败并回报，不再落到 probe 分支静默试跑。
                                raise RuntimeError(f"unsupported job_type {_job_type}")
                            engines = await asyncio.to_thread(
                                _run_one_probe_job, adapter, pcfg, template_ref, job_id,
                                asyncio.get_running_loop())
                            await _report_probe_result(
                                job_id, provider_id, "succeeded", engines, "", _worker_name,
                                trace_id=_trace_id, traceparent=_job_tp)
                            log.info(f"[probe-job] {job_id} succeeded engines={len(engines)} "
                                     f"provider={provider_id} template={template_ref} "
                                     f"trace_id={_trace_id or '-'} "
                                     f"worker_version={_current_worker_version()}")
                        except Exception as _pe:
                            _perr = str(_pe)
                            _ledger_missing = _perr.startswith("probe ledger missing")
                            _pe_result = {"ledger_missing": True} if _ledger_missing else None
                            log.warning(f"[probe-job] {job_id} failed "
                                        f"trace_id={_trace_id or '-'}: {_perr}")
                            await _report_probe_result(
                                job_id, provider_id, "failed", [], _perr[:500], _worker_name,
                                _pe_result, trace_id=_trace_id, traceparent=_job_tp)
                        finally:
                            _hb.cancel()
                            try:
                                await _hb
                            except (asyncio.CancelledError, Exception) as _hbe:  # 收尾幂等
                                log.debug(f"[probe-job] heartbeat drain on cancel: {type(_hbe).__name__}")
                except Exception as _le:
                    log.warning(f"[probe-job] claim loop error: {_le}")
                    await asyncio.sleep(5)

        if _probe_executor_enabled():
            asyncio.create_task(_probe_job_loop())

        # 心跳不报 probe_results（本机无引擎）
        await _cloud_run_loop(client, ids, config, engine_by_rid, runtimes, device)
        return 0

    _exit_code = asyncio.run(_amain())
    # BUG-10 修复：退出时清理 DNS override（进程级 monkey-patch 恢复）
    try:
        from src.kernel.devbox_dns import cleanup_dns_override
        cleanup_dns_override()
    except Exception as _e:
        log.warning(f"DNS override cleanup failed: {_e}")
    if _exit_code != 0:
        sys.exit(_exit_code)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )
    main()
