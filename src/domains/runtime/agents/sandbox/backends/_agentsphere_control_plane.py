"""Template catalogue: one interface, REST proxy now, SDK later.

e2b 2.42.0 has no template-listing API, but the AgentSphere control plane
serves ``GET /v2/templates`` with the same ``X-API-KEY`` the SDK uses.  The
capability therefore lives behind a tiny strategy interface:

    TemplateCatalog.list_templates()
      ├─ SdkTemplateCatalog        (used automatically when the SDK adds it)
      └─ ControlPlaneCatalog       (REST proxy, current implementation)

``build_template_catalog()`` prefers the SDK whenever it exposes a listing
function, so a future SDK release is a one-line swap at the composition root
and no call site changes.  The SDK object is never patched.
"""
from __future__ import annotations

import inspect
import json
import urllib.error
import urllib.request
from typing import Any, Protocol, runtime_checkable

from ._agentsphere_common import (
    _DEFAULT_REQUEST_TIMEOUT,
    AgentSphereConfigError,
    AgentSphereRuntimeError,
    _classify_error,
    _obj_get,
    log,
)

_TEMPLATES_PATH = "/v2/templates"


@runtime_checkable
class TemplateCatalog(Protocol):
    def list_templates(self) -> list[dict]: ...


def _normalize_template(item: Any) -> dict:
    names = _obj_get(item, ("names",), []) or []
    if not isinstance(names, list):
        names = []
    name = str(_obj_get(item, ("name",), "") or (names[0] if names else "") or "")
    status = _obj_get(item, ("buildStatus", "status"), "") or ""
    return {
        "template_id": str(_obj_get(item, ("templateID", "template_id"), "") or ""),
        "name": name,
        "aliases": [str(n) for n in names if str(n)],
        "status": str(status).lower(),
        "description": str(_obj_get(item, ("description",), "") or ""),
        "cpu_count": _obj_get(item, ("cpuCount", "cpu_count")),
        "memory_mb": _obj_get(item, ("memoryMB", "memory_mb")),
        "disk_size_mb": _obj_get(item, ("diskSizeMB", "disk_size_mb")),
        "gateway_id": str(_obj_get(item, ("gatewayID", "gateway_id"), "") or ""),
        "public": bool(_obj_get(item, ("public",), False)),
    }

class ControlPlaneCatalog:
    """REST proxy over the AgentSphere control plane (current implementation)."""

    def __init__(self, api_url: str, api_key: str,
                 request_timeout: int = _DEFAULT_REQUEST_TIMEOUT):
        self._base = str(api_url or "").rstrip("/")
        self._api_key = str(api_key or "")
        self._timeout = int(request_timeout or _DEFAULT_REQUEST_TIMEOUT)

    def list_templates(self) -> list[dict]:
        payload = self._get(_TEMPLATES_PATH)
        if isinstance(payload, dict):
            payload = payload.get("templates") or payload.get("data") or []
        if not isinstance(payload, list):
            raise AgentSphereRuntimeError(
                "runtime_error: control plane template payload is not a list")
        return [_normalize_template(item) for item in payload]

    def _get(self, path: str) -> Any:
        if not self._base:
            raise AgentSphereConfigError("config_missing: api_url is required")
        if not self._api_key:
            raise AgentSphereConfigError("config_missing: api_key is required")
        req = urllib.request.Request(
            f"{self._base}{path}", method="GET",
            headers={"X-API-KEY": self._api_key, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read(200).decode("utf-8", "replace")
            except (OSError, UnicodeError) as read_exc:
                log.debug(f"[agentsphere] control plane error body unreadable: {read_exc}")
                body = ""
            if body:
                exc.args = (f"{exc}: {body}",)
            raise _classify_error(exc) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise _classify_error(exc) from exc
        try:
            return json.loads(raw)
        except ValueError as exc:
            log.warning(f"[agentsphere] control plane {path} returned non-JSON")
            raise AgentSphereRuntimeError(
                f"runtime_error: control plane GET {path} returned non-JSON") from exc


class SdkTemplateCatalog:
    """Uses the SDK as soon as it exposes a template listing function.

    The SDK contract is intentionally minimal: the function must be callable
    with no arguments. If a future SDK requires credentials/options, the
    composition root keeps using the control-plane proxy instead of guessing a
    signature that would silently fail.
    """

    def __init__(self, list_fn):
        self._list_fn = list_fn

    def list_templates(self) -> list[dict]:
        raw = self._list_fn()
        items = raw if isinstance(raw, list) else []
        return [_normalize_template(item) for item in items]


def _callable_without_required_args(fn: Any) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    for p in params:
        if p.default is inspect.Parameter.empty and p.kind in (
                p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY):
            return False
    return True


def _find_sdk_list_fn(sdk: Any):
    for obj_name, fn_name in (("Sandbox", "list_templates"),
                              ("Template", "list_templates"),
                              ("Template", "list")):
        obj = getattr(sdk, obj_name, None)
        fn = getattr(obj, fn_name, None) if obj is not None else None
        if callable(fn):
            return fn
    return None


def build_template_catalog(sdk: Any, config: dict) -> TemplateCatalog:
    """Composition root: SDK first, control-plane REST proxy as fallback."""
    cfg = dict(config or {})
    fn = _find_sdk_list_fn(sdk)
    if callable(fn) and _callable_without_required_args(fn):
        return SdkTemplateCatalog(fn)
    return ControlPlaneCatalog(
        str(cfg.get("api_url") or ""),
        str(cfg.get("api_key") or ""),
        int(cfg.get("request_timeout") or _DEFAULT_REQUEST_TIMEOUT),
    )
