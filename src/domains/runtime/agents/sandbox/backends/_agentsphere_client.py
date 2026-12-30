from __future__ import annotations

import threading
from typing import Any

from ._agentsphere_common import (
    _DEFAULT_TIMEOUT,
    _LIST_MAX_PAGES,
    _LIST_PAGE_LIMIT,
    AgentSphereConfigError,
    AgentSphereError,
    AgentSphereRuntimeError,
    AgentSphereTemplateError,
    _call_fn,
    _classify_error,
    _is_not_found,
    _normalize_templates,
    coerce_bool,
    _obj_get,
    _require_config,
    _reraise_programming_error,
    _SandboxAbsent,
    log,
    resolve_template_target,
    warn_http_gateway_secure,
)
from ._agentsphere_control_plane import build_template_catalog


def _target_key(target: dict | None) -> tuple[str, str]:
    """Effective routing key for one template target (single source)."""
    t = target or {}
    return (str(t.get("gateway_url") or ""), str(t.get("sandbox_url") or ""))


class AgentSphereClient:

    def __init__(self, sdk_loader, config: dict | None, extension_factory=None,
                 template_catalog_factory=None):
        self._sdk_loader = sdk_loader
        self._config = dict(config or {})
        self._sdk = None
        self._extension_factory = extension_factory
        self._extension_obj = None
        self._template_catalog_factory = template_catalog_factory
        self._template_catalog_obj = None
        self._warned_http_secure = False
        self._lock = threading.Lock()

    @property
    def sdk(self) -> Any:
        if self._sdk is None:
            with self._lock:
                if self._sdk is None:
                    self._sdk = self._sdk_loader()
        return self._sdk

    def _options(self, template_id: str = "") -> dict:
        api_url, api_key, _provider_gateway = _require_config(self._config)
        target = resolve_template_target(self._config, template_id)
        gateway_url = target.get("gateway_url") or ""
        options: dict[str, Any] = {
            "api_key": api_key,
            "api_url": api_url,
        }
        sandbox_url = target.get("sandbox_url") or gateway_url
        if sandbox_url:
            options["sandbox_url"] = sandbox_url
        request_timeout = self._config.get("request_timeout")
        if request_timeout:
            options["request_timeout"] = float(request_timeout)
        return options

    def _extension(self):
        """Return the injected SDK extension, preparing it on first use (事前)."""
        if self._extension_obj is None:
            factory = self._extension_factory
            if factory is None:
                from . import _agentsphere_e2b_token

                factory = _agentsphere_e2b_token.extension
            self._extension_obj = factory(self.sdk)
            self._extension_obj.prepare()
        return self._extension_obj

    def _sandbox_cls(self) -> Any:
        sdk = self.sdk
        if not isinstance(getattr(sdk, "Sandbox", None), type):
            return sdk
        # 事前 prepare + 事中 scoped class: the token is injected by the
        # AgentSphere-owned subclass before the SDK builds envd clients, and the
        # official SDK class is never patched.
        return self._extension().scoped_class()

    def _create_fn(self):
        cls = self._sandbox_cls()
        fn = getattr(cls, "create", None)
        if callable(fn):
            return fn
        sandboxes = getattr(self.sdk, "sandboxes", None)
        fn = getattr(sandboxes, "create", None) if sandboxes is not None else None
        if callable(fn):
            return fn
        raise AgentSphereRuntimeError("runtime_error: e2b SDK has no Sandbox.create")

    def _connect_fn(self):
        cls = self._sandbox_cls()
        fn = getattr(cls, "connect", None)
        if callable(fn):
            return fn
        sandboxes = getattr(self.sdk, "sandboxes", None)
        fn = getattr(sandboxes, "connect", None) if sandboxes is not None else None
        if callable(fn):
            return fn
        raise AgentSphereRuntimeError("runtime_error: e2b SDK has no Sandbox.connect")

    def _list_fn(self):
        cls = getattr(self.sdk, "Sandbox", None)
        fn = getattr(cls, "list", None) if cls is not None else None
        if callable(fn):
            return fn
        sandboxes = getattr(self.sdk, "sandboxes", None)
        fn = getattr(sandboxes, "list", None) if sandboxes is not None else None
        if callable(fn):
            return fn
        raise AgentSphereRuntimeError("runtime_error: e2b SDK has no sandbox listing")

    def create_sandbox(self, *, template_id: str = "", timeout: float = _DEFAULT_TIMEOUT,
                       envs: dict | None = None, metadata: dict | None = None,
                       gateway_url: str = "", sandbox_url: str = "") -> Any:
        target = resolve_template_target(self._config, template_id)
        tid = target.get("template_id") or str(template_id or "").strip()
        if not tid:
            raise AgentSphereTemplateError("template_unavailable: template_id 不能为空")
        options = self._options(tid)
        effective_cfg = dict(self._config)
        effective_cfg.setdefault("gateway_url", target.get("gateway_url") or "")
        if target.get("sandbox_url") and not effective_cfg.get("gateway_url"):
            effective_cfg["gateway_url"] = target["sandbox_url"]
        if not self._warned_http_secure:
            self._warned_http_secure = warn_http_gateway_secure(effective_cfg)
        if gateway_url:
            options["sandbox_url"] = gateway_url
        if sandbox_url:
            options["sandbox_url"] = sandbox_url
        kwargs = dict(options)
        kwargs["template"] = tid
        kwargs["timeout"] = int(timeout) if timeout else int(self._config.get("timeout") or _DEFAULT_TIMEOUT)
        kwargs["secure"] = coerce_bool(self._config.get("secure", False))
        if envs:
            kwargs["envs"] = dict(envs)
        if metadata:
            kwargs["metadata"] = dict(metadata)
        try:
            fn = self._create_fn()
            sandbox = _call_fn(fn, **kwargs)
        except AgentSphereError:
            raise
        except Exception as exc:
            _reraise_programming_error(exc)
            raise _classify_error(exc, template_id=tid) from exc
        if sandbox is None:
            raise AgentSphereRuntimeError("runtime_error: sandbox create returned no sandbox")
        self._extension().verify(sandbox)          # 事后：令牌必须已落到 envd 头
        return sandbox

    def connect(self, sandbox_id: str, *, template_id: str = "") -> Any:
        if not template_id:
            gateways = {key for _tid, key in self._template_targets("")}
            if len(gateways) > 1:
                raise AgentSphereConfigError(
                    "config_missing: connect 需要显式 template_id（模板跨多个 AgentSphere gateway）")
        options = self._options(template_id)
        try:
            fn = self._connect_fn()
            try:
                sandbox = _call_fn(fn, sandbox_id, **options)
            except TypeError as exc:
                if "positional" in str(exc).lower():
                    sandbox = _call_fn(fn, sandbox_id=sandbox_id, **options)
                else:
                    raise
        except AgentSphereError:
            raise
        except Exception as exc:
            _reraise_programming_error(exc)
            raise _classify_error(exc, template_id=template_id) from exc
        if sandbox is None:
            raise AgentSphereRuntimeError("runtime_error: sandbox connect returned no sandbox")
        self._extension().verify(sandbox)          # 事后：令牌必须已落到 envd 头
        return sandbox


    def _template_targets(self, template_id: str = "") -> list[tuple[str, tuple[str, str]]]:
        """(template_id, effective target key) pairs, one per distinct target.

        Control-plane calls ignore sandbox_url; templates that share a gateway
        only duplicate requests, so keep the first id per distinct
        (gateway_url, sandbox_url).  Single source for connect() and iteration.
        """
        seen: set[tuple[str, str]] = set()
        out: list[tuple[str, tuple[str, str]]] = []
        for tid in self.target_template_ids(template_id):
            key = _target_key(resolve_template_target(self._config, tid))
            if key in seen:
                continue
            seen.add(key)
            out.append((tid, key))
        return out

    def _distinct_template_targets(self, template_id: str = "") -> list[str]:
        return [tid for tid, _key in self._template_targets(template_id)]

    def target_template_ids(self, template_id: str = "") -> list[str]:
        if template_id:
            return [template_id]
        default_tid = str(self._config.get("template_id") or "").strip()
        templates = _normalize_templates(self._config.get("templates"), strict=False)
        ids = ([default_tid] if default_tid else []) + [
            t["template_id"] for t in templates if t.get("template_id")]
        return list(dict.fromkeys(ids)) or [""]

    def kill_sandbox(self, sandbox_id: str, *, template_id: str = "") -> bool | None:
        """Return True when killed, None when already absent (404/F=False)."""
        first_error: AgentSphereError | None = None
        for tid in self._distinct_template_targets(template_id):
            try:
                return self._kill_sandbox_on_gateway(sandbox_id, tid)
            except _SandboxAbsent:
                continue
            except AgentSphereError as exc:
                if template_id:
                    raise
                if first_error is None:
                    first_error = exc
                log.warning(
                    f"[agentsphere] kill {sandbox_id} on template {tid!r} failed: {exc}")
        if first_error is not None:
            raise first_error
        return None

    def _kill_sandbox_on_gateway(self, sandbox_id: str, template_id: str) -> bool:
        try:
            sandbox = self.connect(sandbox_id, template_id=template_id)
        except AgentSphereError as exc:
            if _is_not_found(exc) or _is_not_found(exc.__cause__ or exc):
                raise _SandboxAbsent() from exc
            raise
        except Exception as exc:
            _reraise_programming_error(exc)
            if _is_not_found(exc):
                raise _SandboxAbsent() from exc
            raise _classify_error(exc, template_id=template_id) from exc
        try:
            is_running = getattr(sandbox, "is_running", None)
            if callable(is_running):
                try:
                    if not bool(is_running()):
                        return True
                except Exception as exc:  # noqa: BLE001
                    _reraise_programming_error(exc)
                    log.debug(f"[agentsphere] sandbox is_running probe failed: {exc}")
            kill = getattr(sandbox, "kill", None)
            if not callable(kill):
                cls = getattr(self.sdk, "Sandbox", None)
                kill = getattr(cls, "kill", None) if cls is not None else None
                if callable(kill):
                    result = _call_fn(kill, sandbox_id, **self._options(template_id))
                    return None if result is False else True
                raise AgentSphereRuntimeError("runtime_error: sandbox has no kill method")
            result = _call_fn(kill)
            # e2b returns False when the sandbox is already gone: absent, not
            # a failure (the provider audits it as ``absent``).
            return None if result is False else True
        except AgentSphereError:
            raise
        except Exception as exc:
            _reraise_programming_error(exc)
            if _is_not_found(exc):
                return True
            raise _classify_error(exc, template_id=template_id) from exc

    def _iter_items(self, raw: Any) -> list:
        if raw is None:
            return []
        next_items = getattr(raw, "next_items", None)
        if callable(next_items):
            out = []
            for _ in range(_LIST_MAX_PAGES):
                try:
                    page = next_items()
                except Exception as exc:  # noqa: BLE001
                    _reraise_programming_error(exc)
                    log.warning(
                        f"[agentsphere] sandbox listing failed during pagination "
                        f"after {len(out)} items: {type(exc).__name__}: {exc}")
                    return out
                if not page:
                    return out
                out.extend(list(page))
                if not getattr(raw, "has_next", True):
                    return out
            if getattr(raw, "has_next", False):
                log.warning(
                    f"[agentsphere] sandbox listing truncated after "
                    f"{_LIST_MAX_PAGES} pages (page limit={_LIST_PAGE_LIMIT}); "
                    f"remaining sandboxes were not listed")
            return out
        if isinstance(raw, dict):
            for key in ("sandboxes", "items", "data", "results"):
                value = raw.get(key)
                if isinstance(value, (list, tuple)):
                    return list(value)
            return [raw]
        if isinstance(raw, (list, tuple)):
            return list(raw)
        items = getattr(raw, "items", None)
        if isinstance(items, (list, tuple)):
            return list(items)
        try:
            return list(raw)
        except TypeError:
            return []

    def list_sandboxes(self, *, template_id: str = "") -> list[dict]:
        options = self._options(template_id)
        kwargs = dict(options)
        kwargs.setdefault("limit", _LIST_PAGE_LIMIT)
        try:
            fn = self._list_fn()
            raw = _call_fn(fn, **kwargs)
        except AgentSphereError:
            raise
        except Exception as exc:
            _reraise_programming_error(exc)
            raise _classify_error(exc, template_id=template_id) from exc
        out: list[dict] = []
        for item in self._iter_items(raw):
            sandbox_id = str(_obj_get(item, ("sandbox_id", "sandboxId",
                                             "sandboxID", "id"), "") or "").strip()
            if not sandbox_id:
                continue
            state = _obj_get(item, ("state", "status"), "") or ""
            if hasattr(state, "value"):
                state = state.value
            metadata = _obj_get(item, ("metadata",), {}) or {}
            template = _obj_get(item, ("template_id", "templateID",
                                       "templateId"), "") or ""
            template_name = _obj_get(item, ("template_name", "templateName",
                                            "templateAlias", "alias", "name"), "") or ""
            engine_type = _obj_get(item, ("engine_type", "engineType"), "") or ""
            if not engine_type and isinstance(metadata, dict):
                engine_type = metadata.get("engine_type") or metadata.get("engineType") or ""
            if not engine_type and template:
                # SandboxInfo carries no engine type. Only fill it when the
                # provider config names exactly one engine for this template;
                # a multi-engine template is ambiguous, so leave it empty.
                for tpl in _normalize_templates(self._config.get("templates"), strict=False):
                    if tpl.get("template_id") == str(template):
                        engines = tpl.get("engines") or []
                        if len(engines) == 1:
                            engine_type = str(engines[0])
                        break
            out.append({
                "sandbox_id": sandbox_id,
                "state": str(state).lower(),
                "metadata": dict(metadata) if isinstance(metadata, dict) else {},
                "template_id": str(template),
                "template_name": str(template_name),
                "engine_type": str(engine_type),
            })
        return out

    def _template_catalog(self):
        # self.sdk takes the same non-reentrant lock, so build the catalogue
        # before entering the critical section.
        if self._template_catalog_obj is not None:
            return self._template_catalog_obj
        factory = self._template_catalog_factory or build_template_catalog
        catalog = factory(self.sdk, self._config)
        with self._lock:
            if self._template_catalog_obj is None:
                self._template_catalog_obj = catalog
        return self._template_catalog_obj

    def list_templates(self) -> list[dict] | None:
        """Template catalogue: SDK when it exposes one, control plane otherwise.

        e2b 2.42.0 has no template listing, but the AgentSphere control plane
        serves ``GET /v2/templates`` with the same API key; the strategy is
        chosen at composition time, so a future SDK release swaps in without
        touching call sites.
        """
        try:
            return self._template_catalog().list_templates()
        except AgentSphereError:
            raise
        except Exception as exc:
            _reraise_programming_error(exc)
            raise _classify_error(exc) from exc

    def sandbox_metadata(self, sandbox_id: str, *, template_id: str = "") -> dict | None:
        first_error: AgentSphereError | None = None
        for tid in self._distinct_template_targets(template_id):
            try:
                metadata = self._sandbox_metadata_for(sandbox_id, template_id=tid)
            except AgentSphereError as exc:
                if template_id:
                    raise
                if first_error is None:
                    first_error = exc
                log.warning(
                    f"[agentsphere] metadata {sandbox_id} on template {tid!r} failed: {exc}")
                continue
            if metadata is not None:
                return metadata
        if first_error is not None:
            raise first_error
        return None

    def _sandbox_metadata_for(self, sandbox_id: str, *, template_id: str = "") -> dict | None:
        options = self._options(template_id)
        cls = self._sandbox_cls()
        info = None
        try:
            get_info = getattr(cls, "get_info", None)
            if callable(get_info):
                info = _call_fn(get_info, sandbox_id, **options)
            else:
                sandbox = self.connect(sandbox_id, template_id=template_id)
                get_info = getattr(sandbox, "get_info", None)
                info = _call_fn(get_info, **options) if callable(get_info) else sandbox
        except AgentSphereError:
            raise
        except Exception as exc:
            _reraise_programming_error(exc)
            if _is_not_found(exc):
                return None
            raise _classify_error(exc, template_id=template_id) from exc
        if info is None:
            return None
        metadata = _obj_get(info, ("metadata",), None)
        if isinstance(metadata, dict):
            return dict(metadata)
        if isinstance(info, dict):
            for key in ("sandboxes", "items", "data"):
                value = info.get(key)
                if isinstance(value, (list, tuple)) and value:
                    target = str(sandbox_id or "").strip()
                    for item in value:
                        item_id = str(_obj_get(item, ("sandbox_id", "sandboxId",
                                                      "sandboxID", "id"), "") or "").strip()
                        if not item_id or item_id != target:
                            continue
                        item_metadata = _obj_get(item, ("metadata",), None)
                        return dict(item_metadata) if isinstance(item_metadata, dict) else {}
                    return {}
            return {}
        return {}

    def health_ping(self) -> bool:
        self.list_sandboxes()
        return True
