"""AgentSphere-owned extension for the official E2B SDK (traffic access token).

AgentSphere extends the E2B control plane: sandbox create/connect responses
carry a ``traffic_access_token`` and every envd (data plane) request must carry
the ``e2b-traffic-access-token`` header.  The official ``e2b==2.42.0`` SDK
forwards the token to ``Sandbox(...)`` but never copies it into the envd
connection headers, and exposes no public option for extra envd headers.

This module is AgentSphere's own composition layer around the vendor SDK.  It
follows an explicit before / during / after lifecycle instead of patching the
official classes process-wide:

* **before** (:meth:`AgentSphereSdkExtension.prepare`): validate the SDK
  surface, build (and cache) the scoped sandbox class, record diagnostics.
* **during** (:meth:`AgentSphereSdkExtension.scoped_class`): the AgentSphere
  client runs ``create``/``connect`` through that subclass; its constructor
  injects the token before the SDK builds the envd clients.
* **after** (:meth:`AgentSphereSdkExtension.verify`): confirm the token really
  reached the connection headers when the gateway issued one, and expose
  :func:`traffic_headers` for user-issued HTTP against ``get_host(port)``.

Only the AgentSphere client instantiates the scoped subclass, so the official
E2B classes and every other sandbox backend stay untouched.  This replaces the
former out-of-tree ``agentsphere_e2b_patch`` wheel (no external download, no
``.pth`` auto-import, no global monkey-patching).  Only the traffic-token
extension is implemented; the template-build extensions of that wheel
(``network_configuration`` / ``alias`` / ``gateway_id`` / ...) are not used by
this backend.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)

TRAFFIC_HEADER = "e2b-traffic-access-token"
_EXTRA_ATTR = "_ConnectionConfig__extra_sandbox_headers"


class AgentSphereExtensionError(RuntimeError):
    """The SDK extension could not deliver the required traffic token."""


def traffic_headers(sandbox: Any) -> dict[str, str]:
    """Headers for user-issued HTTP against ``sandbox.get_host(port)``."""
    token = getattr(sandbox, "traffic_access_token", None)
    return {TRAFFIC_HEADER: str(token)} if token else {}


def _inject(opts: dict) -> None:
    token = opts.get("traffic_access_token")
    config = opts.get("connection_config")
    if not token or config is None:
        return
    extra = getattr(config, _EXTRA_ATTR, None)
    if not isinstance(extra, dict):
        log.warning(
            "[agentsphere] connection_config has no %s; "
            "traffic access token was not injected", _EXTRA_ATTR)
        return
    extra[TRAFFIC_HEADER] = str(token)


class AgentSphereSdkExtension:
    """Composition layer that adds AgentSphere's traffic token to the SDK."""

    def __init__(self, sdk: Any) -> None:
        self._sdk = sdk
        self._scoped: type | None = None
        self._prepared = False

    # ---------------- before ----------------
    def prepare(self) -> AgentSphereSdkExtension:
        """Validate the SDK surface and build the scoped class (事前)."""
        base = getattr(self._sdk, "Sandbox", None)
        if not isinstance(base, type):
            raise AgentSphereExtensionError(
                "sdk_missing: e2b SDK exposes no Sandbox")
        if self._scoped is None:
            self._scoped = _scoped_class(base)
        self._prepared = True
        log.debug("[agentsphere] sdk extension ready (scope=%s)", base.__name__)
        return self

    @property
    def is_ready(self) -> bool:
        return self._prepared and self._scoped is not None

    # ---------------- during ----------------
    def scoped_class(self) -> type:
        """Sandbox class the client must instantiate (事中)."""
        if not self.is_ready:
            self.prepare()
        assert self._scoped is not None
        return self._scoped

    # ---------------- after ----------------
    def verify(self, sandbox: Any) -> None:
        """Fail fast when the gateway issued a token that did not land (事后).

        A sandbox without ``traffic_access_token`` means the gateway did not
        issue one (that is a provider-side decision, so only logged); a token
        that exists but is missing from the connection headers is a bug in the
        extension contract and raises.
        """
        token = getattr(sandbox, "traffic_access_token", None)
        if not token:
            log.debug("[agentsphere] gateway issued no traffic token for sandbox")
            return
        config = getattr(sandbox, "connection_config", None)
        extra = getattr(config, _EXTRA_ATTR, None) if config is not None else None
        if not isinstance(extra, dict) or extra.get(TRAFFIC_HEADER) != str(token):
            raise AgentSphereExtensionError(
                "traffic_token_not_injected: the AgentSphere SDK extension did "
                "not reach the envd connection headers")

    def traffic_headers(self, sandbox: Any) -> dict[str, str]:
        return traffic_headers(sandbox)


# Caches are keyed by id() but values keep the SDK module / base class alive
# (extension holds ``sdk``; subclass holds ``__bases__``), so a stale entry can
# never be hit while the original object still exists.  A process normally has
# one SDK generation; the bound + reset hook cover repeated generations/tests.
# rationale: SDK 模块每进程只加载一次（实测 1 代际）；8 覆盖测试/热重载与多模板，
# 超限整体清空，防止进程内缓存无界增长（明确业务要求：状态必须有界）。
_MAX_CACHE_ENTRIES = 8
_extensions: dict[int, AgentSphereSdkExtension] = {}
_scoped_classes: dict[int, type] = {}


def reset_caches() -> None:
    """Drop cached SDK extensions/scoped classes (tests, SDK reload)."""
    _extensions.clear()
    _scoped_classes.clear()


def _store(cache: dict[int, object], key: int, value: object) -> None:
    if key not in cache and len(cache) >= _MAX_CACHE_ENTRIES:
        cache.clear()
    cache[key] = value


def _scoped_class(base: type) -> type:
    cached = _scoped_classes.get(id(base))
    if cached is not None:
        return cached

    class AgentSphereSandbox(base):  # type: ignore[misc, valid-type]
        def __init__(self, *args, **kwargs):
            _inject(kwargs)
            super().__init__(*args, **kwargs)

    AgentSphereSandbox.__name__ = "AgentSphereSandbox"
    _store(_scoped_classes, id(base), AgentSphereSandbox)
    return AgentSphereSandbox


def extension(sdk: Any) -> AgentSphereSdkExtension:
    """Return the process-wide extension for ``sdk`` (cached per module)."""
    key = id(sdk)
    ext = _extensions.get(key)
    if ext is None:
        ext = AgentSphereSdkExtension(sdk)
        _store(_extensions, key, ext)
    return ext


def is_active() -> bool:
    """Whether at least one SDK extension has been prepared."""
    return any(ext.is_ready for ext in _extensions.values())
