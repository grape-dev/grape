import asyncio, json, logging, os, random, time

from src.domains.runtime.engine.runtime_id_guard import (
    RUNTIME_ID_MISSING,
    RuntimeIdMissingError,
    missing_runtime_id_error,
    parse_runtime_id,
)
from src.kernel.env_values import env_int
from src.kernel.sandbox_status_metrics import record_failure as _record_sandbox_status_failure

log = logging.getLogger("devops-bot")

_DEFAULT_RETRY_JITTER = 0.2
_DEFAULT_RETRY_BUDGET_SECONDS = 90.0


def _client_retry_jitter() -> float:
    raw = os.environ.get("GRAPE_CLIENT_RETRY_JITTER", "")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_RETRY_JITTER
    return min(0.5, max(0.0, val))


def _client_retry_budget() -> float:
    raw = os.environ.get("GRAPE_CLIENT_RETRY_BUDGET_SECONDS", "")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_RETRY_BUDGET_SECONDS
    return max(0.0, val)


def _monotonic() -> float:
    return time.monotonic()


def _next_backoff(base: float, cap: float, jitter: "float | None" = None) -> float:
    j = _client_retry_jitter() if jitter is None else jitter
    d = min(float(base), float(cap))
    return max(0.0, d * (1.0 - j + 2.0 * j * random.random()))


class RetryableError(Exception):
    pass


class RuntimeGoneError(Exception):

    def __init__(self, path: str = "", text: str = ""):
        super().__init__(path)
        self.path = path
        self.text = text


class CredentialRevokedError(Exception):
    pass


class ReportBatchError(Exception):

    def __init__(self, status: int, text: str = ""):
        super().__init__(f"http {status}: {text}")
        self.status = status
        self.text = text


NON_BATCH_4XX_STATUSES = (401, 404, 408, 429)

# Issue #5281：一手错误帧上报体量上限。复审 F5：上限之外必须留痕（截断标记/丢弃计数），
# 否则事件详情看不出「证据被截短」，会把不完整的帧当成完整根因。
# 不是协议上限：两值均可由 env 覆盖（GRAPE_TASK_ERROR_FRAMES / _CHARS），
# 实测分布见 docs/issue-5281/pending-values.md（Issue #5281 复审 F5）。
MAX_TASK_ERROR_FRAMES = env_int("GRAPE_TASK_ERROR_FRAMES", 5, minimum=1)
MAX_TASK_ERROR_CHARS = env_int("GRAPE_TASK_ERROR_CHARS", 300, minimum=1)
_TRUNCATED_MARK = "…[truncated]"


def clip_task_errors(task_errors) -> list:
    """收敛待上报的一手错误帧：保留原顺序，截断/超限都留可见标记（复审 F5）。"""
    items = [str(e) for e in (task_errors or []) if str(e or "").strip()]
    kept = [e if len(e) <= MAX_TASK_ERROR_CHARS else e[:MAX_TASK_ERROR_CHARS] + _TRUNCATED_MARK
            for e in items[:MAX_TASK_ERROR_FRAMES]]
    dropped = len(items) - len(kept)
    if dropped > 0:
        tail = f"…[{dropped} more error frames dropped]"
        if kept:
            kept[-1] = f"{kept[-1]} {tail}"
        else:
            kept = [tail]
    return kept

# 任务已不存在 / 已不归属本凭据：服务端 task_access 归属校验拒绝时固定回
# 404 {"detail": "not found"}（Issue #4422 IDOR 修复，故意与「任务不存在」同形）。
# 必须与「网络错误，拿不到结论」区分开——前者是终态（调用方应清理本地会话），
# 后者只是本轮查不到。历史上 404 被当成网络错误无限重试，导致外部 worker 上的
# 幽灵会话每 0.5s 对已不归自己的任务刷日志（2026-12-03 404 风暴：峰值 200+ QPS）。
TASK_NOT_FOUND = "not_found"


class RuntimeClient:
    def __init__(self, server: str, token: str, max_connections: int | None = None,
                 timeout: float = 30.0):
        if max_connections is None:
            try:
                max_connections = int(os.environ.get("RUNTIME_CLIENT_MAX_CONNECTIONS", "30"))
            except ValueError:
                max_connections = 30
        self.base = server.rstrip("/")
        self.token = token
        self._timeout_secs = timeout
        self._timeout = None
        self._connector = None
        self._session = None
        self._max_connections = max_connections
        self.last_http_error = None
        self.consecutive_failures = 0
        self.heartbeat_fail_streak = 0
        self._uid_by_rid = {}
        self._v2_enabled = True
        self.last_register_detail = []
        self.last_register_invalid_ids: list[str] = []
        self._killed_sandbox_ids: set[str] = set()
        self._load_engine_uids()


    @property
    def _uid_store_path(self) -> str:
        import os
        return os.environ.get("GRAPE_WORKER_UID_FILE") or "worker-engine-uids.json"

    def _load_engine_uids(self) -> None:
        try:
            import json, os
            if not os.path.exists(self._uid_store_path):
                return
            with open(self._uid_store_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._uid_by_rid = {int(k): str(v) for k, v in (data or {}).items()
                               if str(v or "").strip()}
        except Exception as e:
            log.warning(f"worker uid store load failed (fallback v1): {e}")

    def persist_engine_uids(self) -> None:
        try:
            import json
            tmp = self._uid_store_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({str(k): v for k, v in self._uid_by_rid.items()}, f)
            import os
            os.replace(tmp, self._uid_store_path)
        except Exception as e:
            log.warning(f"worker uid store persist failed: {e}")

    def uid_for(self, runtime_id: int) -> str:
        return self._uid_by_rid.get(int(runtime_id)) or ""

    def _remember_register_detail(self, detail: list) -> None:
        for r in detail or []:
            if isinstance(r, dict) and r.get("id") is not None and r.get("engine_uid"):
                self._uid_by_rid[int(r["id"])] = str(r["engine_uid"]).strip().lower()
        if detail:
            self.persist_engine_uids()


    async def _request_raw(self, method: str, path: str, body=None, retries: int = 1, session=None):
        delay = 2
        attempt = 0
        _started = _monotonic()
        _budget = _client_retry_budget()
        while True:
            if session is not None:
                _sess = session
            else:
                await self._ensure_session()
                _sess = self._session
            headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
            try:
                async with _sess.request(method, self.base + path, json=body, headers=headers) as resp:
                    text = ""
                    try:
                        text = await resp.text()
                    except Exception:
                        pass
                    data = None
                    try:
                        data = await resp.json(content_type=None)
                    except Exception:
                        data = None
                    if resp.status in (408, 429) or resp.status >= 500:
                        raise RetryableError(f"http {resp.status}")
                    return resp.status, data, text
            except RetryableError:
                if attempt >= retries or (_budget > 0 and _monotonic() - _started >= _budget):
                    return 0, None, ""
                await asyncio.sleep(_next_backoff(delay, 32))
                delay = min(delay * 2, 32)
                attempt += 1
            except (asyncio.CancelledError, KeyboardInterrupt):
                raise
            except Exception as e:
                log.warning(f"RuntimeClient raw {method} {path} error: {e}")
                if attempt >= retries or (_budget > 0 and _monotonic() - _started >= _budget):
                    return 0, None, ""
                await asyncio.sleep(_next_backoff(delay, 32))
                delay = min(delay * 2, 32)
                attempt += 1

    @staticmethod
    def _is_blank_not_found(status: int, data, text: str) -> bool:
        if status not in (404, 405):
            return False
        if isinstance(data, dict):
            detail = data.get("detail")
            if isinstance(detail, dict) and detail.get("code"):
                return False
            if data.get("code"):
                return False
        if "UNKNOWN_ENGINE_UID" in (text or ""):
            return False
        return True

    @staticmethod
    def _is_task_scoped_404(status: int, text: str) -> bool:
        if status != 404:
            return False
        _text = text or ""
        try:
            data = json.loads(_text)
        except ValueError:
            return '"detail":"notfound"' in _text.replace(" ", "")
        if isinstance(data, dict):
            return data.get("detail") == "not found"
        return False

    @staticmethod
    def _is_uid_stale(data, text: str) -> bool:
        if isinstance(data, dict):
            detail = data.get("detail")
            if isinstance(detail, dict) and detail.get("code") == "UNKNOWN_ENGINE_UID":
                return True
            if data.get("code") == "UNKNOWN_ENGINE_UID":
                return True
        return "UNKNOWN_ENGINE_UID" in (text or "")

    async def _v2_first(self, path_v2: str, payload: dict, v1_call, *args, **kwargs):
        if self._v2_enabled:
            status, data, text = await self._request_raw("POST", path_v2, payload, retries=1)
            if status == 200:
                return data
            if self._is_blank_not_found(status, data, text):
                self._v2_enabled = False
                log.warning(f"v2 endpoint missing (old server?) -> switch to v1 and remember: {path_v2}")
            elif self._is_uid_stale(data, text):
                log.warning(f"v2 engine_uid stale (re-derive window?) -> fallback v1: {path_v2}")
            elif status:
                log.warning(f"v2 call failed (status={status}) -> fallback v1: {path_v2}")
        return await v1_call(*args, **kwargs)

    async def claim_v2_capabilities(self, engine_uid: str) -> dict | None:
        status, data, text = await self._request_raw(
            "GET", f"/api/runtime/runtimes/uid/{engine_uid}/tasks/claim-capabilities", None, retries=1)
        if status == 200 and isinstance(data, dict):
            return data
        return None


    async def _ensure_session(self):
        if self._session is None or self._session.closed:
            import aiohttp
            self._connector = aiohttp.TCPConnector(
                limit=self._max_connections,
                force_close=False,
                enable_cleanup_closed=True,
                keepalive_timeout=30,
                ssl=False,
            )
            self._timeout = aiohttp.ClientTimeout(
                total=self._timeout_secs,
                connect=10,
                sock_read=30,
            )
            self._session = aiohttp.ClientSession(
                connector=self._connector,
                timeout=self._timeout,
            )

    async def reset_session(self):
        log.warning("resetting aiohttp session (clearing stale connections)")
        await self.close()
        self._connector = None
        self._session = None

    def _note_success(self) -> None:
        self.consecutive_failures = 0

    def _note_failure(self) -> None:
        self.consecutive_failures += 1

    async def _request(self, method: str, path: str, body=None, retries: int = 4,
                       error_sink: dict | None = None, session=None) -> dict | None:
        self.last_http_error = None
        _started = _monotonic()
        _budget = _client_retry_budget()

        def _record(status: int, text: str):
            _err = {"status": status, "text": text}
            self.last_http_error = _err
            if error_sink is not None:
                error_sink.clear()
                error_sink.update(_err)

        delay = 4
        attempt = 0
        while True:
            if session is not None:
                _sess = session
            else:
                await self._ensure_session()
                _sess = self._session
            headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
            try:
                async with _sess.request(method, self.base + path, json=body, headers=headers) as resp:
                    if resp.status in (408, 429) or resp.status >= 500:
                        raise RetryableError(f"http {resp.status}")
                    if resp.status == 404 and "runtime" in path:
                        _404txt = ""
                        try:
                            _404txt = (await resp.text())[:200]
                        except Exception as _e:  # noqa: BLE001 - best effort, falls back to "unknown"
                            log.debug(f"runtime 404 body read failed: {_e}")
                        raise RuntimeGoneError(path, _404txt)
                    if resp.status == 401:
                        txt = (await resp.text())[:200]
                        log.warning(f"RuntimeClient {method} {path} -> 401 (credential revoked): {txt}")
                        raise CredentialRevokedError(path)
                    if resp.status >= 400:
                        txt = (await resp.text())[:200]
                        _record(resp.status, txt)
                        if resp.status == 410:
                            log.info(f"RuntimeClient {method} {path} -> 410 (task terminated): {txt}")
                        else:
                            log.warning(f"RuntimeClient {method} {path} -> {resp.status}: {txt}")
                        return None
                    self._note_success()
                    if resp.status == 204:
                        return {}
                    try:
                        return await resp.json()
                    except Exception:
                        return {}
            except CredentialRevokedError:
                raise
            except RuntimeGoneError as _rge:
                log.warning(f"runtime_gone: {path}, clearing and re-registering")
                _record(404, getattr(_rge, "text", "") or "runtime gone")
                return None
            except RetryableError:
                if attempt >= retries or (_budget > 0 and _monotonic() - _started >= _budget):
                    log.warning(f"RuntimeClient {method} {path} retries exhausted")
                    _record(0, "retries exhausted")
                    self._note_failure()
                    return None
                await asyncio.sleep(_next_backoff(delay, 64))
                delay = min(delay * 2, 64)
                attempt += 1
            except (asyncio.CancelledError, KeyboardInterrupt):
                raise
            except Exception as e:
                log.warning(f"RuntimeClient {method} {path} error: {e}")
                if attempt >= retries or (_budget > 0 and _monotonic() - _started >= _budget):
                    _record(0, str(e)[:200])
                    self._note_failure()
                    return None
                await asyncio.sleep(_next_backoff(delay, 64))
                delay = min(delay * 2, 64)
                attempt += 1

    async def register(self, runtimes: list[dict], device_name: str = "",
                       cli_version: str = "", local_skills: list[dict] | None = None,
                       provider: str = "") -> tuple[list[int], str]:
        payload = {"device_name": device_name, "cli_version": cli_version, "runtimes": runtimes}
        if local_skills is not None:
            payload["local_skills"] = local_skills
        if provider:
            payload["provider"] = provider
        data = await self._request("POST", "/api/runtime/register", payload)
        if not data:
            return [], ""
        _detail = [r for r in (data.get("runtimes") or []) if isinstance(r, dict)]
        self.last_register_detail = _detail
        ids: list[int] = []
        invalid_ids: list[str] = []
        for r in _detail:
            rid = parse_runtime_id(r.get("id"))
            if rid is None:
                invalid_ids.append(str(r.get("id")))
            else:
                ids.append(rid)
        self.last_register_invalid_ids = invalid_ids
        if invalid_ids:
            err = missing_runtime_id_error(",".join(invalid_ids), context="register_reply")
            log.error(f"{RUNTIME_ID_MISSING} {err.message} — register reply carried "
                      f"{len(invalid_ids)} invalid runtime id(s); kept {len(ids)} valid id(s) "
                      f"and scheduling re-register for the rest: {invalid_ids}")
        try:
            self._remember_register_detail(
                [r for r in _detail if parse_runtime_id(r.get("id")) is not None])
        except Exception as _e:
            log.warning(f"register uid map persist failed: {_e}")
        return ids, (data.get("probe_url") or "")

    async def latest_version(self) -> str:
        data = await self._request("GET", "/api/runtime/install/latest", retries=1)
        return (data or {}).get("version", "")

    async def _heartbeat_session(self):
        import aiohttp
        if getattr(self, "_hb_session", None) is None or self._hb_session.closed:
            self._hb_session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=2, force_close=False,
                                               enable_cleanup_closed=True,
                                               keepalive_timeout=30, ssl=False),
                timeout=aiohttp.ClientTimeout(total=self._timeout_secs, connect=10, sock_read=30),
            )
        return self._hb_session

    async def _poll_session(self):
        import aiohttp
        if getattr(self, "_poll_session_obj", None) is None or self._poll_session_obj.closed:
            self._poll_session_obj = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=4, force_close=False,
                                               enable_cleanup_closed=True,
                                               keepalive_timeout=15, ssl=False),
                timeout=aiohttp.ClientTimeout(total=8, connect=4, sock_read=5),
            )
        return self._poll_session_obj

    async def get_task_env_full(self, task_id: str) -> dict:
        data = await self._request("GET", f"/api/runtime/tasks/{task_id}/env", retries=2)
        if data:
            _env = data.get("env", {})
            if data.get("llm_cred_missing"):
                _env["llm_cred_missing"] = True
                _env["llm_cred_source"] = data.get("llm_cred_source", "")
                _env["llm_cred_hint"] = data.get("llm_cred_hint", "")
                _env["llm_cred_stage"] = data.get("llm_cred_stage", "")
                _env["llm_cred_cause"] = data.get("llm_cred_cause", "")
                if data.get("env_error"):
                    _env["env_error"] = True
                if data.get("error_code"):
                    _env["error_code"] = data.get("error_code", "")
                if data.get("env_assembly_stage"):
                    _env["env_assembly_stage"] = data.get("env_assembly_stage", "")
            return _env
        _http_err = getattr(self, "last_http_error", None) or {}
        return {
            "llm_cred_missing": True,
            "llm_cred_source": "env_error",
            "llm_cred_stage": "fetch_env",
            "llm_cred_cause": f"http_{_http_err.get('status', 0)}",
            "llm_cred_hint": "任务环境获取失败（worker 侧 /env 请求失败），请查看平台日志后重试",
        }

    async def issue_proxy_token_remote(self, task_id: str, backend_name: str = "") -> str:
        body = {"backend_name": backend_name} if backend_name else {}
        data = await self._request("POST", f"/api/runtime/tasks/{task_id}/proxy-token", body, retries=2)
        if data:
            return data.get("token", "")
        return ""

    async def revoke_proxy_token_remote(self, task_id: str) -> None:
        await self._request("DELETE", f"/api/runtime/tasks/{task_id}/proxy-token", {}, retries=1)


    async def sandbox_provider_report(self, platform: str, endpoint: str = "",
                                      api_key: str = "", ssl_cert: str = "",
                                      device_name: str = "", templates: list | None = None,
                                      template_engines: list | None = None) -> dict:
        payload = {"platform": platform, "endpoint": endpoint, "api_key": api_key,
                   "ssl_cert": ssl_cert, "device_name": device_name,
                   "templates": templates or [],
                   "template_engines": template_engines or []}
        try:
            data = await self._request("POST", "/api/runtime/sandbox-provider-report",
                                       payload, retries=2)
            return data or {}
        except Exception as _e:
            log.warning(f"sandbox_provider_report request failed: {_e}")
            return {}

    async def get_templates(self) -> list[dict]:
        data = await self._request("GET", "/api/settings/sandbox-templates", retries=2)
        if data:
            return data.get("templates", [])
        return []

    async def get_provider_configs(self) -> dict:
        data = await self._request("GET", "/api/runtime/provider-configs", retries=2)
        if not data:
            return {}
        from src.domains.runtime.agents.sandbox.backends import get_adapter
        providers = data.get("providers", [])
        configs = {}
        for p in providers:
            _pid = p.get("id", 0)
            if not _pid:
                continue
            _platform = p.get("platform", "")
            adapter = get_adapter(_platform)
            if not adapter:
                log.error(f"no adapter for platform '{_platform}', provider {_pid} skipped")
                continue
            configs[_pid] = adapter.normalize_db_config(p)
        return configs

    async def whoami(self) -> dict:
        return await self._request("GET", "/api/runtime/whoami", retries=1) or {}


    async def install_pending(self, resources: "dict | None" = None) -> "dict | None":
        import urllib.parse
        q = ""
        if resources:
            pairs = [(k, str(v)) for k, v in (resources or {}).items() if v is not None]
            if pairs:
                q = "?" + urllib.parse.urlencode(pairs)
        return await self._request("GET", "/api/install/pending" + q, retries=1)

    async def install_report(self, payload: dict) -> "dict | None":
        return await self._request("POST", "/api/install/report", body=payload, retries=3)

    async def get_cloud_runtimes(self) -> list[dict]:
        data = await self._request("GET", "/api/runtime/cloud-runtimes", retries=2)
        if not data:
            return []
        return data.get("runtimes", [])

    async def get_provider_active_sandboxes(self, provider_id: "int | str",
                                            task_id: str = "") -> dict:
        _path = f"/api/runtime/provider-configs/{provider_id}/active-sandboxes"
        if str(task_id or "").strip():
            from urllib.parse import quote as _q
            _path += f"?task_id={_q(str(task_id), safe='')}"
        data = await self._request("GET", _path, retries=1)
        if not data:
            return {"active_count": 0, "max_sandboxes": 10}
        return data

    async def report_sandbox_status(self, task_id: str, issue_id: str, repo_key: str,
                                    sandbox_id: str, state: str = "running",
                                    provider: str = "", agent_installed: int = 0,
                                    template_id: str = "", template_name: str = "",
                                    engine_type: str = "", provider_id: "int | str" = 0,
                                    error: str = ""):
        _issue_id = str(issue_id or "")
        _provider_id = ""
        if not (provider_id is None or provider_id == "" or provider_id == "0"
                or (isinstance(provider_id, int) and not isinstance(provider_id, bool)
                    and provider_id == 0)):
            _provider_id = str(provider_id)
        _is_killed = bool(state == "killed" and sandbox_id)
        if _is_killed:
            if sandbox_id in self._killed_sandbox_ids:
                log.info(f"report_sandbox_status: killed already reported/in-flight "
                         f"for {sandbox_id}, skip")
                return {}
            self._killed_sandbox_ids.add(sandbox_id)
        _sink: dict = {}
        try:
            data = await self._request(
                "POST", f"/api/runtime/tasks/{task_id}/sandbox-status",
                {"issue_id": _issue_id, "repo_key": repo_key,
                 "sandbox_id": sandbox_id, "state": state,
                 "provider": provider, "agent_installed": agent_installed,
                 "template_id": template_id, "template_name": template_name,
                 "engine_type": engine_type, "provider_id": _provider_id,
                 "error": error}, retries=2, error_sink=_sink)
        except BaseException:
            if _is_killed:
                self._killed_sandbox_ids.discard(sandbox_id)
            raise
        _ok = isinstance(data, dict) and data.get("status") == "ok"
        if not _ok:
            if _is_killed:
                self._killed_sandbox_ids.discard(sandbox_id)
            if data is None:
                _err = _sink or getattr(self, "last_http_error", None) or {}
                _status = _err.get("status") or 0
                _body = str(_err.get("text") or "")[:200]
            else:
                _status = 200
                _body = str(data)[:200]
            log.warning(f"sandbox_status_report_failed task={task_id} state={state} "
                        f"status={_status}: {_body}")
            _record_sandbox_status_failure(_status)
            try:
                await self.report_messages(task_id, [{
                    "type": "error",
                    "data": f"sandbox_status_report_failed state={state} "
                            f"status={_status} body={_body}",
                }])
            except Exception as _me:
                log.warning(f"sandbox_status_report_failed: task_message write failed: {_me}")
            return None
        return data

    async def task_start(self, task_id: str, workspace_identity: dict | None = None):
        payload = {}
        if workspace_identity:
            payload["workspace_identity"] = dict(workspace_identity)
        return await self._request("POST", f"/api/runtime/tasks/{task_id}/start", payload)

    async def heartbeat(self, runtime_ids: list[int], log_lines: list = None, metrics: dict = None, probe_results: dict = None) -> dict | None:
        _raw_ids = list(runtime_ids or [])
        _valid_ids = [rid for rid in (parse_runtime_id(x) for x in _raw_ids) if rid is not None]
        if len(_valid_ids) != len(_raw_ids):
            _bad = [str(x) for x in _raw_ids if parse_runtime_id(x) is None]
            log.error(f"{RUNTIME_ID_MISSING} heartbeat dropped {len(_bad)} invalid runtime "
                      f"id(s) (host probe cannot address them): {_bad}")
        if not _valid_ids and _raw_ids:
            log.error(f"{RUNTIME_ID_MISSING} heartbeat skipped: no valid runtime id "
                      f"(raw={_raw_ids}); re-register will be retried with backoff")
            return None
        runtime_ids = _valid_ids
        payload = {"runtime_ids": runtime_ids}
        if log_lines:
            payload["log_lines"] = log_lines
        if metrics:
            payload.update(metrics)
        if probe_results:
            payload["probe_results"] = probe_results
        _hb = await self._heartbeat_session()
        _uids = [self.uid_for(rid) for rid in (runtime_ids or [])]
        _uids = [u for u in _uids if u]
        if _uids and self._v2_enabled:
            payload["engine_uids"] = _uids
            status, data, text = await self._request_raw(
                "POST", "/api/runtime/heartbeat-v2", payload, retries=2)
            if status == 200:
                self.heartbeat_fail_streak = 0
                return data
            if self._is_blank_not_found(status, data, text):
                self._v2_enabled = False
                log.warning("heartbeat-v2 endpoint missing (old server?) -> switch to v1 and remember")
            else:
                log.warning(f"heartbeat-v2 failed (status={status}) -> fallback v1")
            payload.pop("engine_uids", None)
        result = await self._request("POST", "/api/runtime/heartbeat", payload, retries=3,
                                     session=_hb)
        if result is None:
            self.heartbeat_fail_streak += 1
        else:
            self.heartbeat_fail_streak = 0
        return result

    def heartbeat_offline(self, threshold: int = 3) -> bool:
        return self.heartbeat_fail_streak >= max(1, int(threshold))

    async def claim(self, runtime_id: int, supports_obs_url: bool = False,
                    prefer_fallback: bool = False) -> dict | None:
        _payload = {"supports_obs_url": supports_obs_url, "prefer_fallback": prefer_fallback}
        runtime_id = self._guard_runtime_id(runtime_id, "claim")
        _uid = self.uid_for(runtime_id)
        if _uid and self._v2_enabled:
            _payload["runtime_id"] = runtime_id
            return await self._v2_first(
                f"/api/runtime/runtimes/uid/{_uid}/tasks/claim", _payload,
                self._claim_v1, runtime_id, supports_obs_url, prefer_fallback)
        return await self._claim_v1(runtime_id, supports_obs_url, prefer_fallback)

    async def _claim_v1(self, runtime_id: int, supports_obs_url: bool = False,
                        prefer_fallback: bool = False) -> dict | None:
        data = await self._request("POST", f"/api/runtime/runtimes/{runtime_id}/tasks/claim",
                                   {"supports_obs_url": supports_obs_url, "prefer_fallback": prefer_fallback},
                                   retries=1)
        if not data:
            return None
        return data

    async def claim_by_tag(self, runtime_id: int, tag: str,
                           supports_obs_url: bool = False,
                           prefer_fallback: bool = False) -> dict | None:
        _payload = {"supports_obs_url": supports_obs_url, "prefer_fallback": prefer_fallback}
        runtime_id = self._guard_runtime_id(runtime_id, "claim_by_tag")
        _uid = self.uid_for(runtime_id)
        if _uid and self._v2_enabled:
            _payload["runtime_id"] = runtime_id
            return await self._v2_first(
                f"/api/runtime/runtimes/uid/{_uid}/tasks/claim-by-tag/{tag}", _payload,
                self._claim_by_tag_v1, runtime_id, tag, supports_obs_url, prefer_fallback)
        return await self._claim_by_tag_v1(runtime_id, tag, supports_obs_url, prefer_fallback)

    async def _claim_by_tag_v1(self, runtime_id: int, tag: str,
                               supports_obs_url: bool = False,
                               prefer_fallback: bool = False) -> dict | None:
        _poll = await self._poll_session()
        data = await self._request("POST",
                                   f"/api/runtime/runtimes/{runtime_id}/tasks/claim-by-tag/{tag}",
                                   {"supports_obs_url": supports_obs_url, "prefer_fallback": prefer_fallback},
                                   retries=1, session=_poll)
        if not data:
            return None
        return data

    async def get_tags(self, runtime_id: int) -> list[str]:
        tags, _reason = await self.probe_tags(runtime_id)
        return tags

    def _guard_runtime_id(self, runtime_id, context: str) -> int:
        rid = parse_runtime_id(runtime_id)
        if rid is None:
            err = missing_runtime_id_error(runtime_id, context=context)
            log.error(f"{RUNTIME_ID_MISSING} {err.message}")
            raise err
        return rid

    async def probe_tags(self, runtime_id) -> tuple[list[str], str]:
        rid = parse_runtime_id(runtime_id)
        if rid is None:
            err = missing_runtime_id_error(runtime_id, context="tags_probe")
            log.error(f"{RUNTIME_ID_MISSING} {err.message}")
            return [], "id_missing"
        status, data, _text = await self._request_raw(
            "GET", f"/api/runtime/runtimes/{rid}/tags", retries=1,
            session=await self._poll_session())
        if status == 200:
            raw = data.get("tags") if isinstance(data, dict) else None
            tags = [t for t in (raw or []) if isinstance(t, str) and t]
            return tags, ("" if tags else "no_tags")
        if status == 401:
            return [], "unauthorized"
        if status == 404:
            return [], "not_found"
        if status == 400:
            log.error(f"{RUNTIME_ID_MISSING} server rejected runtime_id={rid} as invalid (400)")
            return [], "id_missing"
        if status == 0:
            return [], "network"
        return [], f"http_{status}"

    async def get_task_env(self, task_id: str) -> dict:
        data = await self._request("GET", f"/api/runtime/tasks/{task_id}/env", retries=1)
        if not data:
            return {}
        return data.get("env") or {}

    async def report_progress(self, task_id: str, summary: str = "", step: int = 0,
                              total: int = 0, engine_uid: str = ""):
        _uid = (engine_uid or "").strip().lower()
        if _uid and self._v2_enabled:
            status, data, text = await self._request_raw(
                "POST", f"/api/runtime/tasks/{task_id}/progress-v2",
                {"summary": summary, "step": step, "total": total, "engine_uid": _uid}, retries=1)
            if status == 200:
                return
            if self._is_blank_not_found(status, data, text):
                self._v2_enabled = False
        await self._request("POST", f"/api/runtime/tasks/{task_id}/progress",
                            {"summary": summary, "step": step, "total": total}, retries=1)

    async def report_messages(self, task_id: str, messages: list):
        try:
            _sink: dict = {}
            data = await self._request("POST", f"/api/runtime/tasks/{task_id}/messages",
                                       {"messages": messages}, retries=6, error_sink=_sink)
            if data is None:
                _err = _sink or getattr(self, "last_http_error", None) or {}
                _status = _err.get("status") or 0
                if _status == 410:
                    return None
                if 400 <= _status < 500 and _status not in NON_BATCH_4XX_STATUSES:
                    raise ReportBatchError(_status, _err.get("text") or "")
                if self._is_task_scoped_404(_status, _err.get("text") or ""):
                    log.warning(f"report_messages: task {task_id} no longer ours/gone (404), "
                                f"returning None to stop reporting")
                    return None
                try:
                    _state = await self.get_task_state(task_id)
                    if _state in ("failed", "cancelled", "completed", TASK_NOT_FOUND):
                        log.info(f"report_messages: task {task_id} is {_state} on server, returning None")
                        return None
                except CredentialRevokedError:
                    raise
                except Exception:
                    pass
                log.warning(f"report_messages: task {task_id} network error (status={_status}), returning empty dict to continue")
                return {}
            return data
        except CredentialRevokedError:
            raise
        except ReportBatchError:
            raise
        except Exception as e:
            log.warning(f"report_messages: task {task_id} exception: {e}, returning empty dict to continue")
            return {}

    async def report_usage(self, task_id: str, usage: dict):
        await self._request("POST", f"/api/runtime/tasks/{task_id}/usage", usage, retries=1)

    async def complete(self, task_id: str, result_text: str, exit_code: int, session_id: str = "",
                       work_dir: str = "", engine: str = "", run_token: str = "",
                       engine_uid: str = "", error_sink: dict | None = None,
                       task_errors=None, write_denied: bool = False):
        # 必须 return：补报队列以 "resp is not None" 作为 ack 判据（漏 return 会导致条目
        # 永不出队、每 10s 无限重放，2026-10-19 补报重放事故根因）。
        # Issue #1011：engine_uid 非空时 v2-first（按 uid 校验归属，不一致 403 → 回退 v1）。
        # Issue #5281：task_errors 为引擎 turn/stream 级 error 帧（一手失败证据），
        # 服务端据此写 failure_info.message（优先于 result_text 进度叙述）；旧服务端
        # 忽略未知字段，兼容。
        _errs = clip_task_errors(task_errors)
        _uid = (engine_uid or "").strip().lower()
        if _uid and self._v2_enabled:
            status, data, text = await self._request_raw(
                "POST", f"/api/runtime/tasks/{task_id}/complete-v2",
                {"result_text": result_text, "exit_code": exit_code,
                 "session_id": session_id, "work_dir": work_dir,
                 "engine": engine, "run_token": run_token, "engine_uid": _uid,
                 "task_errors": _errs,
                 # Issue #5370：worker 侧「拒绝写 ∧ 无 git 改动」判定结果；旧服务端
                 # 忽略未知字段，向后兼容。
                 "write_denied": bool(write_denied)}, retries=1)
            if status == 200:
                return data or {}
            if self._is_blank_not_found(status, data, text):
                self._v2_enabled = False
        return await self._request("POST", f"/api/runtime/tasks/{task_id}/complete",
                                   {"result_text": result_text, "exit_code": exit_code,
                                    "session_id": session_id, "work_dir": work_dir,
                                    "engine": engine, "run_token": run_token,
                                    "task_errors": _errs,
                                    "write_denied": bool(write_denied)}, retries=4,
                                   error_sink=error_sink)

    async def fail(self, task_id: str, error: str, exit_code: int = -1, run_token: str = "",
                   engine_uid: str = "", error_sink: dict | None = None,
                   error_code: str = ""):
        _uid = (engine_uid or "").strip().lower()
        if _uid and self._v2_enabled:
            status, data, text = await self._request_raw(
                "POST", f"/api/runtime/tasks/{task_id}/fail-v2",
                {"error": error, "exit_code": exit_code, "run_token": run_token,
                 "engine_uid": _uid, "error_code": error_code or ""}, retries=1)
            if status == 200:
                return data or {}
            if self._is_blank_not_found(status, data, text):
                self._v2_enabled = False
        return await self._request("POST", f"/api/runtime/tasks/{task_id}/fail",
                                   {"error": error, "exit_code": exit_code, "run_token": run_token,
                                    "error_code": error_code or ""}, retries=4,
                                   error_sink=error_sink)

    async def requeue(self, task_id: str, force: bool = False, run_token: str = "",
                      queue_wait: str = ""):
        return await self._request("POST", f"/api/runtime/tasks/{task_id}/requeue",
                                   {"force": bool(force), "run_token": run_token,
                                    "queue_wait": str(queue_wait or "")}, retries=4)

    async def get_task_state(self, task_id: str) -> str:
        _sink: dict = {}
        data = await self._request("GET", f"/api/runtime/tasks/{task_id}/state",
                                   retries=1, error_sink=_sink)
        if data:
            return data.get("status") or ""
        _err = _sink or getattr(self, "last_http_error", None) or {}
        if self._is_task_scoped_404(int(_err.get("status") or 0), _err.get("text") or ""):
            return TASK_NOT_FOUND
        return ""

    async def recover_orphans(self, runtime_id: int, active_task_ids: list[str] | None = None) -> dict:
        body = {} if active_task_ids is None else {"active_task_ids": list(active_task_ids)}
        runtime_id = self._guard_runtime_id(runtime_id, "recover_orphans")
        resp = await self._request("POST", f"/api/runtime/runtimes/{runtime_id}/recover-orphans",
                                   body, retries=2)
        return resp if isinstance(resp, dict) else {}

    async def report_skills(self, runtime_id: int, skills: list[dict]):
        runtime_id = self._guard_runtime_id(runtime_id, "report_skills")
        await self._request("POST", f"/api/runtime/runtimes/{runtime_id}/skills-report",
                            {"skills": skills}, retries=2)

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()
        if self._connector:
            await self._connector.close()
        _hb = getattr(self, "_hb_session", None)
        if _hb is not None and not _hb.closed:
            await _hb.close()
        _poll = getattr(self, "_poll_session_obj", None)
        if _poll is not None and not _poll.closed:
            await _poll.close()
