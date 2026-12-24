import asyncio, json, logging, os, random, re, time

import aiohttp

from src.domains.runtime.engine.runtime_id_guard import (
    RUNTIME_ID_MISSING,
    RuntimeIdMissingError,
    missing_runtime_id_error,
    parse_runtime_id,
)
from src.kernel.endpoint_guard import (EndpointGuardError,
                                       validate_provider_endpoint_url)
from src.kernel.env_values import env_int
from src.kernel.sandbox_status_metrics import record_failure as _record_sandbox_status_failure
from src.kernel.sandbox_orphan import terminal_ack_ok

log = logging.getLogger("devops-bot")

# 退避收敛参数。抖动（默认 ±20%）分散多 worker 的重试时点，避免主控/网关
# 重启后同一秒惊群；总时长上限（默认 90s，0=不限）防止重试链把心跳真空拉长到被判离线。
_DEFAULT_RETRY_JITTER = 0.2
_DEFAULT_RETRY_BUDGET_SECONDS = 90.0

# 长轮询请求总超时 = hold + 余量；连接建立上限（短连接不随 long-poll 拉长）。
# 余量取连接建立上限（_ensure_session/_heartbeat_session 的 connect=10）：hold 到期后
# 服务端还须完成最后一次队列查询并回包，一次往返按一个建连上限计。
_CONNECT_TIMEOUT_CAP_SECONDS = 10.0
_CLAIM_TIMEOUT_GRACE_SECONDS = _CONNECT_TIMEOUT_CAP_SECONDS


def _timeout_kwargs(request_timeout: float | None) -> dict:
    """构造 aiohttp 超时 kwarg；未指定时返回空 dict 沿用会话默认。"""
    if not request_timeout:
        return {}
    return {"timeout": aiohttp.ClientTimeout(
        total=request_timeout,
        connect=min(_CONNECT_TIMEOUT_CAP_SECONDS, request_timeout),
        sock_read=request_timeout)}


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


class WafBlockedError(ReportBatchError):
    """CloudWAF 内容拦截（HTTP 418，Issue #6849）。

    与 413 的体量型失败不同：418 命中规则的是内容本身，拆批重发只会让每一半继续
    命中同一规则。继承 ``ReportBatchError`` 让未适配的 except 分支沿用批次级失败
    语义，上报主流程不会因新类型中断；降级层据类型改走「不拆批、显式占位」。
    """

    def __init__(self, status: int = 418, text: str = "", headers=None):
        super().__init__(status, text)
        self.headers = dict(headers or {})


# 4xx 中「非批次级失败」的状态码——已有专属语义（401 凭据吊销 /
# 404 runtime gone / 408+429 可重试），不得进入 ReportBatchError 拆批降级分支。
# 418（CloudWAF 拦截）走 WafBlockedError 专用分支，同样不进拆批路径。
NON_BATCH_4XX_STATUSES = (401, 404, 408, 429)

# 418 的定位线索在响应头（WAF 标识 / 命中规则 / 请求号）。只保留白名单键并截断：
# 响应头由入口侧构造，无选择地落库会给 task_messages 行放大出不受控的体量。
_WAF_HINT_HEADERS = ("server", "via", "x-request-id")
_WAF_HINT_HEADER_LIMIT = 6


def _waf_hint_headers(resp) -> dict:
    """提取 418 响应里的 WAF 命中线索头（白名单 + ``x-waf-*`` 前缀，截断）。"""
    raw = getattr(resp, "headers", None)
    if not raw:
        return {}
    try:
        items = list(raw.items())
    except Exception:  # noqa: BLE001 - 头不可枚举时不产生线索，不影响错误语义
        return {}
    out = {}
    for key, value in items:
        name = str(key).lower()
        if name in _WAF_HINT_HEADERS or name.startswith("x-waf-"):
            out[name] = str(value)[:120]
            if len(out) >= _WAF_HINT_HEADER_LIMIT:
                break
    return out

# 一手错误帧上报体量上限。复审 F5：上限之外必须留痕（截断标记/丢弃计数），
# 否则事件详情看不出「证据被截短」，会把不完整的帧当成完整根因。
# 不是协议上限：两值均可由 env 覆盖（GRAPE_TASK_ERROR_FRAMES / _CHARS），
# 实测分布见 docs/issue-5281/pending-values.md（复审 F5）。
MAX_TASK_ERROR_FRAMES = env_int("GRAPE_TASK_ERROR_FRAMES", 5, minimum=1)
MAX_TASK_ERROR_CHARS = env_int("GRAPE_TASK_ERROR_CHARS", 300, minimum=1)
_TRUNCATED_MARK = "…[truncated]"


def clip_task_errors(task_errors) -> list:
    """收敛待上报的一手错误帧：保留原顺序，截断/超限都留可见标记（复审 F5）。

    dict 帧保留结构化分类码（``error_kind`` / ``retriable``），只截断其 message
    文本；整条 ``str()`` 会把分类码扁平成文本，收口拿不到结构化判据（Issue #6445）。
    """
    items = []
    for entry in (task_errors or []):
        if isinstance(entry, dict):
            text = str(entry.get("message") or entry.get("error") or "").strip()
            if not text:
                continue
            item = dict(entry)
            item["message"] = text
            items.append(item)
        else:
            text = str(entry or "").strip()
            if text:
                items.append(text)
    kept = []
    for item in items[:MAX_TASK_ERROR_FRAMES]:
        if isinstance(item, dict):
            text = item["message"]
            if len(text) > MAX_TASK_ERROR_CHARS:
                item["message"] = text[:MAX_TASK_ERROR_CHARS] + _TRUNCATED_MARK
        elif len(item) > MAX_TASK_ERROR_CHARS:
            item = item[:MAX_TASK_ERROR_CHARS] + _TRUNCATED_MARK
        kept.append(item)
    dropped = len(items) - len(kept)
    if dropped > 0:
        tail = f"…[{dropped} more error frames dropped]"
        if kept:
            last = kept[-1]
            if isinstance(last, dict):
                last["message"] = f"{last['message']} {tail}"
            else:
                kept[-1] = f"{last} {tail}"
        else:
            kept = [tail]
    return kept

# 任务已不存在 / 已不归属本凭据：服务端 task_access 归属校验拒绝时固定回
# 404 {"detail": "not found"}（IDOR 修复，故意与「任务不存在」同形）。
# 必须与「网络错误，拿不到结论」区分开——前者是终态（调用方应清理本地会话），
# 后者只是本轮查不到。历史上 404 被当成网络错误无限重试，导致外部 worker 上的
# 幽灵会话每 0.5s 对已不归自己的任务刷日志（2026-12-03 404 风暴：峰值 200+ QPS）。
TASK_NOT_FOUND = "not_found"


def load_env_visibility(backend_name: str = "") -> dict | None:
    """读取本机认证契约结论（Issue #6562 生产者产物，缺失返回 None）。

    优先按 backend 读（``env_visibility/<backend>.json``，多引擎互不覆盖）。
    回落 ``latest.json`` 时**必须校验 backend 字段**：latest 是「最近一次任何 backend」
    的结论，把它挂到另一个 runtime 上会把 A 引擎的 fail 报成 B 引擎的结论——闸门据此
    隔离一台其实好的机器。字段为空（老版本产物）才当作兼容口径放行。
    """
    try:
        base = os.environ.get("GRAPE_WORKER_CONFIG_DIR") or os.path.expanduser("~/.grape")
        d = os.path.join(base, "env_visibility")
        path = ""
        if backend_name:
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", backend_name) or "default"
            path = os.path.join(d, f"{name}.json")
        if not path or not os.path.isfile(path):
            path = os.path.join(d, "latest.json")
        if not os.path.isfile(path):
            return None
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        _ev_backend = str(data.get("backend") or "").strip()
        if backend_name and _ev_backend and _ev_backend != str(backend_name).strip():
            # latest.json 属于别的引擎：宁可报「无结论」（闸门放行），也不串结论
            return None
        return data
    except Exception:
        return None


def attach_env_visibility(runtimes: list[dict]) -> list[dict]:
    """把本机最近一次认证契约结论挂到注册载荷的每个引擎上（返回副本）。

    Issue #6562：服务端据此置 env_probe_verdict，否则派发准入没有生产者、永远不可达。
    QA I-4：就地改写调用方的 dict 会污染复用同一批对象的调用方，这里一律复制。
    """
    out: list[dict] = []
    for _r in runtimes or []:
        if not isinstance(_r, dict):
            out.append(_r)
            continue
        if _r.get("env_visibility"):
            out.append(_r)
            continue
        _copy = dict(_r)
        _ev = load_env_visibility(str(_r.get("name") or _r.get("backend") or ""))
        if _ev:
            _copy["env_visibility"] = _ev
        out.append(_copy)
    return out


class RuntimeClient:
    def __init__(self, server: str, token: str, max_connections: int | None = None,
                 timeout: float = 30.0):
        # 池子默认 10 太窄：长任务一次批量上报几百条消息就会占满，心跳、claim、tags
        # 全部排队到 sock_read 超时 → 引擎被判失联（2026-11-15 远端主机实测，
        # 同机的另一租户因为没有长任务所以正常）。默认放宽到 30，env 可调。
        if max_connections is None:
            try:
                max_connections = int(os.environ.get("RUNTIME_CLIENT_MAX_CONNECTIONS", "30"))
            except ValueError:
                max_connections = 30
        self.base = server.rstrip("/")
        self.token = token
        self._timeout_secs = timeout
        self._ssl_arg = self._build_tls_arg()
        self._timeout = None
        self._connector = None
        self._session = None
        self._max_connections = max_connections
        # 最近一次 _request 的 HTTP 错误（status=0 表示网络错误/重试耗尽）
        self.last_http_error = None
        # 请求级连续失败计数。单次 502 被退避重试覆盖即清零；只有「重试
        # 耗尽 / 网络错误」才 +1，避免瞬时抖动被当成离线证据。
        self.consecutive_failures = 0
        # 心跳连续失败次数（按心跳「轮次」计，一轮内部可能已含多次传输级重试）。
        self.heartbeat_fail_streak = 0
        self._uid_by_rid = {}
        self._v2_enabled = True
        self.last_register_detail = []
        # 最近一次注册回包里被判定非法的 runtime id 原始值（逐条过滤后仍保留
        # 合法 id；调用方据此把下次重注册提前，补齐错 id 的引擎）
        self.last_register_invalid_ids: list[str] = []
        # killed 状态按 sandbox_id 幂等去重——cloud_base.kill 内部上报与
        # cloud_worker finally 的 shielded 上报可能重复，同一沙箱终态只发一次 HTTP。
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


    async def _request_raw(self, method: str, path: str, body=None, retries: int = 1, session=None,
                           request_timeout: float | None = None):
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
            _req_kwargs = _timeout_kwargs(request_timeout)
            try:
                async with _sess.request(method, self.base + path, json=body, headers=headers,
                                         **_req_kwargs) as resp:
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
            # body 非 JSON（网关 HTML / 被截断的 200 字符）：退化为「去空格后子串匹配」。
            # 两侧必须同一归一化——haystack 去空格后是 "notfound"，needle 仍带空格时
            # 该分支恒不命中，任务级 404 会被当成网络错误继续重投。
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

    async def _v2_first(self, path_v2: str, payload: dict, v1_call, *args,
                        request_timeout: float | None = None, **kwargs):
        if self._v2_enabled:
            status, data, text = await self._request_raw(
                "POST", path_v2, payload, retries=1, request_timeout=request_timeout)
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


    def _build_tls_arg(self):
        """HTTP uses no TLS; HTTPS verifies by default.

        RUNTIME_TLS_INSECURE=1 disables verification for a self-signed test endpoint.
        RUNTIME_CA_BUNDLE / CLOUD_WORKER_CA_BUNDLE supplies a private CA bundle.
        """
        if not str(self.base or "").lower().startswith("https://"):
            return False
        if str(os.environ.get("RUNTIME_TLS_INSECURE", "0")).lower() in ("1", "true", "yes", "on"):
            log.warning("runtime TLS verification disabled by RUNTIME_TLS_INSECURE")
            return False
        ca = (os.environ.get("RUNTIME_CA_BUNDLE")
              or os.environ.get("CLOUD_WORKER_CA_BUNDLE") or "").strip()
        if ca:
            import ssl
            try:
                return ssl.create_default_context(cafile=ca)
            except Exception as e:
                raise RuntimeError(f"failed to load RUNTIME_CA_BUNDLE={ca}: {e}") from e
        return None

    async def _ensure_session(self):
        if self._session is None or self._session.closed:
            import aiohttp
            self._connector = aiohttp.TCPConnector(
                limit=self._max_connections,
                force_close=False,
                enable_cleanup_closed=True,
                keepalive_timeout=30,
                ssl=self._ssl_arg,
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
                       error_sink: dict | None = None, session=None,
                       request_timeout: float | None = None) -> dict | None:
        self.last_http_error = None
        _started = _monotonic()
        _budget = _client_retry_budget()

        def _record(status: int, text: str, headers: dict | None = None):
            _err = {"status": status, "text": text}
            if headers:
                _err["headers"] = headers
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
            _req_kwargs = _timeout_kwargs(request_timeout)
            try:
                async with _sess.request(method, self.base + path, json=body, headers=headers,
                                         **_req_kwargs) as resp:
                    if resp.status in (408, 429) or resp.status >= 500:
                        raise RetryableError(f"http {resp.status}")
                    if resp.status == 404 and "runtime" in path:
                        # 保留 body：任务级归属校验拒绝（）与「端点不存在/
                        # 服务端重启」都是 404，只有 body 能区分终态与「下轮再查」。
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
                        _record(resp.status, txt,
                                _waf_hint_headers(resp) if resp.status == 418 else None)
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

    def _worker_instance_identity(self) -> dict:
        """Identity this Worker process reports to the server (Issue #6759).

        A credential is shared by every Worker started with the same token; the
        host + working-directory key lets the server tell those instances apart and
        name them when they overwrite each other's device/engine registration.
        """
        cached = getattr(self, "_worker_instance_identity_cache", None)
        if cached:
            return cached
        try:
            from src.domains.runtime.engine.worker_instances import local_instance_identity
            identity = local_instance_identity()
        except Exception as _e:
            log.debug(f"worker instance identity unavailable: {_e}")
            return {}
        self._worker_instance_identity_cache = identity
        return identity

    async def register(self, runtimes: list[dict], device_name: str = "",
                       cli_version: str = "", local_skills: list[dict] | None = None,
                       provider: str = "") -> tuple[list[int], str]:
        payload = {"device_name": device_name, "cli_version": cli_version,
                   "runtimes": attach_env_visibility(runtimes)}
        payload.update(self._worker_instance_identity())
        if local_skills is not None:
            payload["local_skills"] = local_skills
        if provider:
            payload["provider"] = provider
        data = await self._request("POST", "/api/runtime/register", payload)
        for _conflict in ((data or {}).get("instance_conflicts") or []):
            if isinstance(_conflict, dict) and _conflict.get("message"):
                log.warning("worker_identity_conflict: " + str(_conflict["message"]))
        if not data:
            return [], ""
        _detail = [r for r in (data.get("runtimes") or []) if isinstance(r, dict)]
        self.last_register_detail = _detail
        # 注册回包必须回填**真实 id**——非法 id（0/None/"abc"）不再作为
        # runtime_ids 兜底。0 是非法 id，放行就会让后续探活/心跳拼出 /runtimes/0/*
        # 恒 401（生产 15 台 worker 正是这条路径静默失败）。
        # 审查 Optional ①：**逐条过滤**，不因一个异常 id 把整响应判死——同响应里的
        # 合法 id 照常回填（否则单个引擎错 id 会让全部引擎离线到下次注册成功）；非法项
        # 仍作为「注册未完成」信号挂在 `last_register_invalid_ids`，由调用方缩短重注册间隔补齐。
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
                                               keepalive_timeout=30, ssl=self._ssl_arg),
                timeout=aiohttp.ClientTimeout(total=self._timeout_secs, connect=10, sock_read=30),
            )
        return self._hb_session

    async def _poll_session(self):
        import aiohttp
        if getattr(self, "_poll_session_obj", None) is None or self._poll_session_obj.closed:
            self._poll_session_obj = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=4, force_close=False,
                                               enable_cleanup_closed=True,
                                               keepalive_timeout=15, ssl=self._ssl_arg),
                timeout=aiohttp.ClientTimeout(total=8, connect=4, sock_read=5),
            )
        return self._poll_session_obj

    async def get_task_env_full_with_extra(self, task_id: str) -> tuple[dict, bool, dict]:
        """返回 (env, env_extra_included, env_extra_plain)——结果按调用返回，不存实例状态（并发任务安全）。"""
        data = await self._request("GET", f"/api/runtime/tasks/{task_id}/env", retries=2)
        if data:
            _included = bool(data.get("env_extra_included"))
            _plain = data.get("env_extra_plain")
            _plain = _plain if isinstance(_plain, dict) else {}
            # [repo-llm-credential spec A] 透传 env 之外的显式失败标记（llm_cred_missing/
            # hint）——worker 据此不建箱、任务 fail 带指引。
            # 组装异常标记（env_error）与 error_code（LLM_CRED_MISSING /
            # ENV_ASSEMBLY_*）一并透传，worker 据此分流上报并回填终态。
            _env = data.get("env", {})
            if data.get("llm_cred_missing"):
                _env["llm_cred_missing"] = True
                _env["llm_cred_source"] = data.get("llm_cred_source", "")
                _env["llm_cred_hint"] = data.get("llm_cred_hint", "")
                # [] 注入阶段诊断透传：worker 据此判定 env_error 可重试并留痕
                _env["llm_cred_stage"] = data.get("llm_cred_stage", "")
                _env["llm_cred_cause"] = data.get("llm_cred_cause", "")
                if data.get("env_error"):
                    _env["env_error"] = True
                if data.get("error_code"):
                    _env["error_code"] = data.get("error_code", "")
                if data.get("env_assembly_stage"):
                    _env["env_assembly_stage"] = data.get("env_assembly_stage", "")
            return _env, _included, _plain
        # [QA 复审 Optional] _request 重试耗尽/空响应此前返回 {}——worker
        # 无 llm_cred_missing 标记会静默继续（不重试也不 fail，缺 LLM key 跑到引擎侧
        # 才报晦涩 401）。改为映射 llm_cred_missing + source=env_error（stage=fetch_env，
        # cause 取 的 last_http_error 状态码，0 表示网络/重试耗尽），worker 侧
        # 走 有限重试，耗尽后显式 fail 带诊断，不再静默。
        _http_err = getattr(self, "last_http_error", None) or {}
        return {
            "llm_cred_missing": True,
            "llm_cred_source": "env_error",
            "llm_cred_stage": "fetch_env",
            "llm_cred_cause": f"http_{_http_err.get('status', 0)}",
            "llm_cred_hint": "任务环境获取失败（worker 侧 /env 请求失败），请查看平台日志后重试",
        }, False, {}

    async def get_task_env_full(self, task_id: str) -> dict:
        # 用未绑定调用：测试 stub 可能只实现 _request 而不继承本类的方法解析
        _env, _included, _plain = await RuntimeClient.get_task_env_full_with_extra(self, task_id)
        return _env

    async def issue_proxy_token_remote(self, task_id: str, backend_name: str = "") -> str:
        body = {"backend_name": backend_name} if backend_name else {}
        data = await self._request("POST", f"/api/runtime/tasks/{task_id}/proxy-token", body, retries=2)
        if data:
            return data.get("token", "")
        return ""

    async def revoke_proxy_token_remote(self, task_id: str) -> None:
        await self._request("DELETE", f"/api/runtime/tasks/{task_id}/proxy-token", {}, retries=1)

    # ===== [沙箱迁移] cloud_worker 专用 API（旧分支 7857a3592 移植——原迁移漏掉，
    # cloud_worker 启动/心跳/流控链路全部依赖这 4 个方法）=====

    async def sandbox_provider_report(self, platform: str, endpoint: str = "",
                                      api_key: str = "", ssl_cert: str = "",
                                      device_name: str = "", templates: list | None = None,
                                      template_engines: list | None = None) -> dict:
        payload = {"platform": platform, "endpoint": endpoint, "api_key": api_key,
                   "ssl_cert": ssl_cert, "device_name": device_name,
                   "templates": templates or [],
                   "template_engines": template_engines or []}
        # [return_body 移植错位修复 2026-11-10] i7 的 _request 有 return_body 形参，
        # arch 线的没有——原调用传了不存在的 kwarg → 每次 TypeError 被下方 except
        # 吞掉返回 {} → worker 打"reported: provider_id= templates=0"假成功日志，
        # 服务端从未收到上报（S2 provider 模板/引擎永缺的根因）。改为不传该参，
        # 并把真实失败打 WARNING（不再吞成静默假成功）。
        try:
            data = await self._request("POST", "/api/runtime/sandbox-provider-report",
                                       payload, retries=2)
            return data or {}
        except Exception as _e:
            log.warning(f"sandbox_provider_report request failed: {_e}")
            return {}

    async def get_templates(self) -> list[dict]:
        data = await self._request("GET", "/api/settings/sandbox-templates?runtime=1", retries=2)
        if data:
            return data.get("templates", [])
        return []

    async def claim_probe_job(self, *, platforms: list | None = None,
                              worker_version: str = "", worker_name: str = "",
                              capabilities: dict | None = None,
                              limit: int = 1, timeout_s: int | None = None) -> dict:
        _body = {"platforms": platforms or [], "worker_version": worker_version,
                 "worker_name": worker_name, "limit": limit}
        if capabilities:
            _body["capabilities"] = capabilities
        if timeout_s:
            _body["timeout_s"] = timeout_s
        data = await self._request("POST", "/api/runtime/probe-jobs/claim", _body,
                                   retries=1)
        return (data or {}).get("job") or {}

    async def heartbeat_probe_job(self, job_id: str, *, worker_name: str = "") -> dict:
        data = await self._request("POST", f"/api/runtime/probe-jobs/{job_id}/heartbeat",
                                   {"worker_name": worker_name}, retries=1)
        return data or {}

    async def report_probe_job(self, job_id: str, *, provider_id: str,
                               status: str, engines: list | None = None,
                               error: str = "", worker_name: str = "",
                               result: dict | None = None) -> dict:
        data = await self._request("POST", f"/api/runtime/probe-jobs/{job_id}/result", {
            "provider_id": provider_id, "status": status,
            "engines": engines or [], "error": error, "worker_name": worker_name,
            "result": result or {},
        }, retries=2)
        return data or {}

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
            _cfg = adapter.normalize_db_config(p)
            try:
                validate_provider_endpoint_url(
                    str(_cfg.get("api_url") or _cfg.get("endpoint") or ""))
            except EndpointGuardError as exc:
                log.error(f"[provider-endpoint] rejected provider={_pid} platform={_platform} "
                          f"stage=worker-config code={exc.code} reason={exc.message}")
                continue
            configs[_pid] = _cfg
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

    async def report_sandbox_observed(self, *, provider_id: str, sandbox_id: str,
                                      instance_id: str = "",
                                      state: str = "running", generation: int = 0,
                                      observed_at: str = "", worker_id: str = "",
                                      task_id: str = "") -> dict:
        return await self._request(
            "POST", "/api/runtime/sandbox-instances/observed",
            {"provider_id": str(provider_id or ""), "instance_id": instance_id,
             "sandbox_id": sandbox_id,
             "state": state, "generation": int(generation or 0),
             "observed_at": observed_at, "worker_id": worker_id,
             "task_id": task_id}, retries=1) or {}

    async def report_sandbox_observed_batch(self, events: list[dict]) -> dict:
        if not events:
            return {"accepted": 0, "rejected": 0}
        return await self._request("POST", "/api/runtime/sandbox-observations",
                                   {"events": events}, retries=1) or {}

    async def _report_sandbox_status(self, path: str, *, task_id: str, label: str,
                                     issue_id: str = "", repo_key: str = "",
                                     sandbox_id: str = "", state: str = "running",
                                     provider: str = "", agent_installed: int = 0,
                                     template_id: str = "", template_name: str = "",
                                     engine_type: str = "", provider_id: "int | str" = 0,
                                     error: str = "", generation: int = 0,
                                     worker_id: str = "", observed_at: str = "",
                                     desired_state: str = "", tombstone: int = 0):
        """Shared sandbox-status transport for task and probe routes.

        ``task_id`` is empty for probe reports: probe failures must not be written
        into a (non-existent) task message thread; the caller logs them instead.
        Killed de-duplication stays keyed by sandbox_id, same for both routes.
        """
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
                "POST", path,
                {"issue_id": _issue_id, "repo_key": repo_key,
                 "sandbox_id": sandbox_id, "state": state,
                 "provider": provider, "agent_installed": agent_installed,
                 "template_id": template_id, "template_name": template_name,
                 "engine_type": engine_type, "provider_id": _provider_id,
                 "error": error, "generation": int(generation or 0),
                 "worker_id": worker_id, "observed_at": observed_at,
                 "desired_state": desired_state,
                 "tombstone": int(tombstone or 0)}, retries=2, error_sink=_sink)
        except BaseException:
            if _is_killed:
                self._killed_sandbox_ids.discard(sandbox_id)
            raise
        _ok = isinstance(data, dict) and data.get("status") == "ok"
        if not _ok:
            if _is_killed:
                # 未确认落库 → 释放占位，允许后续 legitimate 重报补台账。
                self._killed_sandbox_ids.discard(sandbox_id)
            if data is None:
                _err = _sink or getattr(self, "last_http_error", None) or {}
                _status = _err.get("status") or 0
                _body = str(_err.get("text") or "")[:200]
            else:
                _status = 200
                _body = str(data)[:200]
            log.warning(f"sandbox_status_report_failed {label} state={state} "
                        f"status={_status}: {_body}")
            _record_sandbox_status_failure(_status)
            if task_id:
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

    async def report_sandbox_status(self, task_id: str, issue_id: str, repo_key: str,
                                    sandbox_id: str, state: str = "running",
                                    provider: str = "", agent_installed: int = 0,
                                    template_id: str = "", template_name: str = "",
                                    engine_type: str = "", provider_id: "int | str" = 0,
                                    error: str = "", generation: int = 0,
                                    worker_id: str = "", observed_at: str = "",
                                    desired_state: str = "", tombstone: int = 0):
        """Task sandbox lifecycle report: POST /tasks/{task_id}/sandbox-status."""
        return await self._report_sandbox_status(
            f"/api/runtime/tasks/{task_id}/sandbox-status",
            task_id=task_id, label=f"task={task_id}",
            issue_id=issue_id, repo_key=repo_key, sandbox_id=sandbox_id, state=state,
            provider=provider, agent_installed=agent_installed, template_id=template_id,
            template_name=template_name, engine_type=engine_type, provider_id=provider_id,
            error=error, generation=generation, worker_id=worker_id,
            observed_at=observed_at, desired_state=desired_state, tombstone=tombstone)

    async def report_probe_sandbox_status(self, job_id: str, issue_id: str = "",
                                          repo_key: str = "", sandbox_id: str = "",
                                          state: str = "running", provider: str = "",
                                          agent_installed: int = 0,
                                          template_id: str = "", template_name: str = "",
                                          engine_type: str = "", provider_id: "int | str" = 0,
                                          error: str = "", generation: int = 0,
                                          worker_id: str = "", observed_at: str = "",
                                          desired_state: str = "", tombstone: int = 0):
        """Probe sandbox lifecycle report: POST /probe-jobs/{job_id}/sandbox-status.

        Probe is a job, not a task: no fake ``probe:<job_id>`` task id is sent.
        The server authorizes the job's provider against this credential and derives
        provider/template/origin from the job row.
        """
        return await self._report_sandbox_status(
            f"/api/runtime/probe-jobs/{job_id}/sandbox-status",
            task_id="", label=f"probe_job={job_id}",
            issue_id=issue_id, repo_key=repo_key, sandbox_id=sandbox_id, state=state,
            provider=provider, agent_installed=agent_installed, template_id=template_id,
            template_name=template_name, engine_type=engine_type, provider_id=provider_id,
            error=error, generation=generation, worker_id=worker_id,
            observed_at=observed_at, desired_state=desired_state, tombstone=tombstone)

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
            # 有 id 但全部非法：不发心跳（发了也刷不到任何行），返回 None 让主循环
            # 计入心跳连败 → 达阈值后强制重注册（退避重试，自愈取回真实 id）。
            log.error(f"{RUNTIME_ID_MISSING} heartbeat skipped: no valid runtime id "
                      f"(raw={_raw_ids}); re-register will be retried with backoff")
            return None
        runtime_ids = _valid_ids
        payload = {"runtime_ids": runtime_ids}
        payload.update(self._worker_instance_identity())
        if log_lines:
            payload["log_lines"] = log_lines
        if metrics:
            payload.update(metrics)
        if probe_results:
            payload["probe_results"] = probe_results
        # heartbeat v2-first——engine_uids 优先（uid 优先解析、失效回退
        # runtime_ids、全失效不造行）；空白 404/405 = 旧服务端 → 记忆性回退 v1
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
        # 单次 502 已被 _request 的退避重试覆盖（返回非 None 即成功），
        # 只有整轮重试耗尽才算一次心跳失败，避免瞬时抖动直接判离线。
        if result is None:
            self.heartbeat_fail_streak += 1
        else:
            self.heartbeat_fail_streak = 0
        return result

    def heartbeat_offline(self, threshold: int = 3) -> bool:
        return self.heartbeat_fail_streak >= max(1, int(threshold))

    @staticmethod
    def _claim_request_timeout(wait_seconds: float) -> float | None:
        """长轮询请求超时必须盖住服务端 hold，否则客户端先超时、任务反复重领。"""
        try:
            wait = float(wait_seconds or 0)
        except (TypeError, ValueError):
            return None
        return wait + _CLAIM_TIMEOUT_GRACE_SECONDS if wait > 0 else None

    async def claim(self, runtime_id: int, supports_obs_url: bool = False,
                    prefer_fallback: bool = False, wait_seconds: float = 0.0) -> dict | None:
        _payload = {"supports_obs_url": supports_obs_url, "prefer_fallback": prefer_fallback,
                    "wait_seconds": wait_seconds}
        _req_timeout = self._claim_request_timeout(wait_seconds)
        runtime_id = self._guard_runtime_id(runtime_id, "claim")
        _uid = self.uid_for(runtime_id)
        if _uid and self._v2_enabled:
            _payload["runtime_id"] = runtime_id
            return await self._v2_first(
                f"/api/runtime/runtimes/uid/{_uid}/tasks/claim", _payload,
                self._claim_v1, runtime_id, supports_obs_url, prefer_fallback, wait_seconds,
                request_timeout=_req_timeout)
        return await self._claim_v1(runtime_id, supports_obs_url, prefer_fallback, wait_seconds)

    async def _claim_v1(self, runtime_id: int, supports_obs_url: bool = False,
                        prefer_fallback: bool = False, wait_seconds: float = 0.0) -> dict | None:
        data = await self._request("POST", f"/api/runtime/runtimes/{runtime_id}/tasks/claim",
                                   {"supports_obs_url": supports_obs_url,
                                    "prefer_fallback": prefer_fallback,
                                    "wait_seconds": wait_seconds},
                                   retries=1,
                                   request_timeout=self._claim_request_timeout(wait_seconds))
        if not data:
            return None
        return data

    async def claim_by_tag(self, runtime_id: int, tag: str,
                           supports_obs_url: bool = False,
                           prefer_fallback: bool = False,
                           wait_seconds: float = 0.0) -> dict | None:
        _payload = {"supports_obs_url": supports_obs_url, "prefer_fallback": prefer_fallback,
                    "wait_seconds": wait_seconds}
        _req_timeout = self._claim_request_timeout(wait_seconds)
        runtime_id = self._guard_runtime_id(runtime_id, "claim_by_tag")
        _uid = self.uid_for(runtime_id)
        if _uid and self._v2_enabled:
            _payload["runtime_id"] = runtime_id
            return await self._v2_first(
                f"/api/runtime/runtimes/uid/{_uid}/tasks/claim-by-tag/{tag}", _payload,
                self._claim_by_tag_v1, runtime_id, tag, supports_obs_url, prefer_fallback,
                wait_seconds, request_timeout=_req_timeout)
        return await self._claim_by_tag_v1(runtime_id, tag, supports_obs_url,
                                           prefer_fallback, wait_seconds)

    async def _claim_by_tag_v1(self, runtime_id: int, tag: str,
                               supports_obs_url: bool = False,
                               prefer_fallback: bool = False,
                               wait_seconds: float = 0.0) -> dict | None:
        _poll = await self._poll_session()
        data = await self._request("POST",
                                   f"/api/runtime/runtimes/{runtime_id}/tasks/claim-by-tag/{tag}",
                                   {"supports_obs_url": supports_obs_url,
                                    "prefer_fallback": prefer_fallback,
                                    "wait_seconds": wait_seconds},
                                   retries=1, session=_poll,
                                   request_timeout=self._claim_request_timeout(wait_seconds))
        if not data:
            return None
        return data

    async def claim_bound(self, runtime_id: int, expected_task_id: str,
                          expected_event_seq: int, supports_obs_url: bool = False,
                          prefer_fallback: bool = False) -> dict | None:
        """Issue #7400：bound claim（claim-bound）——按 expected 身份原子领取指定任务。

        服务端判死前补偿把这条请求随心跳下发（wake_claims），worker 取到后自行认领
        并执行；未匹配返回 {"task": null}，不回退 FIFO/广播 claim。
        """
        runtime_id = self._guard_runtime_id(runtime_id, "claim_bound")
        _poll = await self._poll_session()
        data = await self._request(
            "POST", f"/api/runtime/runtimes/{runtime_id}/tasks/claim-bound",
            {"expected_task_id": expected_task_id,
             "expected_event_seq": int(expected_event_seq),
             "supports_obs_url": supports_obs_url, "prefer_fallback": prefer_fallback},
            retries=1, session=_poll)
        return data or None

    async def claim_by_tag_bound(self, runtime_id: int, tag: str, expected_task_id: str,
                                 expected_event_seq: int, supports_obs_url: bool = False,
                                 prefer_fallback: bool = False) -> dict | None:
        """Issue #7400：tag + expected 身份的 bound claim（claim-by-tag-bound）。"""
        runtime_id = self._guard_runtime_id(runtime_id, "claim_by_tag_bound")
        _poll = await self._poll_session()
        data = await self._request(
            "POST",
            f"/api/runtime/runtimes/{runtime_id}/tasks/claim-by-tag-bound/{tag}",
            {"expected_task_id": expected_task_id,
             "expected_event_seq": int(expected_event_seq),
             "supports_obs_url": supports_obs_url, "prefer_fallback": prefer_fallback},
            retries=1, session=_poll)
        return data or None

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

    async def get_task_env_with_extra(self, task_id: str) -> tuple[dict, bool, dict]:
        """返回 (env, env_extra_included, env_extra_plain)——结果按调用返回，不存实例状态（并发任务安全）。"""
        data = await self._request("GET", f"/api/runtime/tasks/{task_id}/env", retries=1)
        if not data:
            return {}, False, {}
        _plain = data.get("env_extra_plain")
        _plain = _plain if isinstance(_plain, dict) else {}
        return (data.get("env") or {}), bool(data.get("env_extra_included")), _plain

    async def get_task_env(self, task_id: str) -> dict:
        _env, _included, _plain = await RuntimeClient.get_task_env_with_extra(self, task_id)
        return _env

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
            # 其余失败（含 uid 失效）回退 v1 口径上报
        await self._request("POST", f"/api/runtime/tasks/{task_id}/progress",
                            {"summary": summary, "step": step, "total": total}, retries=1)

    async def report_messages(self, task_id: str, messages: list):
        try:
            # QA 复审修复：本次调用私有 error_sink，避免并发请求互相覆盖
            # last_http_error 导致 413 被误判为网络错误（吞错语义回归）
            _sink: dict = {}
            # 重试预算必须覆盖「主控/网关滚动重启」的窗口：原来 retries=3 约 28s，
            # 一次部署重启就把整批消息打空（task_messages 零行 → 前端「无执行日志」，
            # 任务停在 running 无会话）。6 次指数退避约 3 分钟，足以跨过重启。
            data = await self._request("POST", f"/api/runtime/tasks/{task_id}/messages",
                                       {"messages": messages}, retries=6, error_sink=_sink)
            if data is None:
                _err = _sink or getattr(self, "last_http_error", None) or {}
                _status = _err.get("status") or 0
                if _status == 410:
                    return None
                # 418 = CloudWAF 内容拦截。拆批重发会让每一半继续命中
                # 同一规则，交给降级层「不拆批、显式错误占位」处理，不得当批次级
                # 4xx 进拆批路径。
                if _status == 418:
                    raise WafBlockedError(_status, _err.get("text") or "",
                                          _err.get("headers") or {})
                # 4xx 批次级失败（413 payload too large / 400 bad request 等）→ 显式抛错，
                # 不得返回 {} 冒充成功（原缺陷根因，）
                if 400 <= _status < 500 and _status not in NON_BATCH_4XX_STATUSES:
                    raise ReportBatchError(_status, _err.get("text") or "")
                # 任务级归属拒绝（404 {"detail":"not found"}）= 任务已不存在/已被接管：
                # 立刻按终态返回 None，停止本次上报与后续 flush。历史缺陷：这里把它当
                # 「网络错误」返回 {}，调用方保留批次下个窗口重投，造成幽灵会话无限重试。
                if self._is_task_scoped_404(_status, _err.get("text") or ""):
                    log.warning(f"report_messages: task {task_id} no longer ours/gone (404), "
                                f"returning None to stop reporting")
                    return None
                # 其余（网络错误/重试耗尽/404 runtime gone）：查一次任务状态区分终态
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
        # engine_uid 非空时 v2-first（按 uid 校验归属，不一致 403 → 回退 v1）。
        # task_errors 为引擎 turn/stream 级 error 帧（一手失败证据），
        # 服务端据此写 failure_info.message（优先于 result_text 进度叙述）；旧服务端
        # 忽略未知字段，兼容。
        # v2 也做业务回执核验——HTTP 200 但 status=error（写库异常）不得当 ack，
        # 否则补报队列会提前出队 → 终态静默丢失。
        _errs = clip_task_errors(task_errors)
        _uid = (engine_uid or "").strip().lower()
        if _uid and self._v2_enabled:
            status, data, text = await self._request_raw(
                "POST", f"/api/runtime/tasks/{task_id}/complete-v2",
                {"result_text": result_text, "exit_code": exit_code,
                 "session_id": session_id, "work_dir": work_dir,
                 "engine": engine, "run_token": run_token, "engine_uid": _uid,
                 "task_errors": _errs,
                 # worker 侧「拒绝写 ∧ 无 git 改动」判定结果；旧服务端
                 # 忽略未知字段，向后兼容。
                 "write_denied": bool(write_denied)}, retries=1)
            if status == 200 and terminal_ack_ok(data):
                return data or {}
            if self._is_blank_not_found(status, data, text):
                self._v2_enabled = False
            # 200 但业务未确认落地 → 继续走 v1，由 v1 回执核验兜底
            # uid 失效（403 MISMATCH/404）→ 回退 v1 口径（按 runtime_id 归属，语义不丢）
        data = await self._request("POST", f"/api/runtime/tasks/{task_id}/complete",
                                   {"result_text": result_text, "exit_code": exit_code,
                                    "session_id": session_id, "work_dir": work_dir,
                                    "engine": engine, "run_token": run_token,
                                    "task_errors": _errs,
                                    "write_denied": bool(write_denied)}, retries=4,
                                   error_sink=error_sink)
        return data if terminal_ack_ok(data) else None

    async def fail(self, task_id: str, error: str, exit_code: int = -1, run_token: str = "",
                   engine_uid: str = "", error_sink: dict | None = None,
                   error_code: str = "", task_errors=None):
        # 同上：fail 是补报队列最常用分支，漏 return 必现「无限重放 + 旧失败原因污染重派后事件」。
        # [发现5 2026-11-27] error_sink：None 语义有歧义（404/410 终态 vs 重试耗尽网络错误），
        # 补报队列需要可靠区分——终态应丢弃条目，网络错误应保留重放（复用 的 sink 机制）。
        # error_code（LLM_CRED_MISSING / ENV_ASSEMBLY_*）随失败上报透传，
        # 服务端回填 task_errors / failure_info；旧服务端忽略未知字段，兼容。
        # 无 assistant 文本的失败没有可读文案承载分类，error 帧随之透传
        # 结构化 error_kind，服务端据此判 provider 空响应恢复。
        # v2 业务回执核验（200 + status=error 不得当 ack）。
        _errs = clip_task_errors(task_errors)
        _uid = (engine_uid or "").strip().lower()
        if _uid and self._v2_enabled:
            status, data, text = await self._request_raw(
                "POST", f"/api/runtime/tasks/{task_id}/fail-v2",
                {"error": error, "exit_code": exit_code, "run_token": run_token,
                 "engine_uid": _uid, "error_code": error_code or "",
                 "task_errors": _errs}, retries=1)
            if status == 200 and terminal_ack_ok(data):
                return data or {}
            if self._is_blank_not_found(status, data, text):
                self._v2_enabled = False
        data = await self._request("POST", f"/api/runtime/tasks/{task_id}/fail",
                                   {"error": error, "exit_code": exit_code, "run_token": run_token,
                                    "error_code": error_code or "",
                                    "task_errors": _errs}, retries=4,
                                   error_sink=error_sink)
        return data if terminal_ack_ok(data) else None

    async def requeue(self, task_id: str, force: bool = False, run_token: str = "",
                      queue_wait: str = "", session_conflict: bool = False):
        return await self._request("POST", f"/api/runtime/tasks/{task_id}/requeue",
                                   {"force": bool(force), "run_token": run_token,
                                    "queue_wait": str(queue_wait or ""),
                                    "session_conflict": bool(session_conflict)}, retries=4)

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
