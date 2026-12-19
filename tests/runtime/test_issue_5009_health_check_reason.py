"""Issue #5009 — sandbox provider 健康检查失败原因可定位。

覆盖 4 组用例：
1. 平台可达 → healthy=true 且 reason 为空串（CLI 契约不变）。
2. 连接超时/拒绝 → reason 前缀 `unreachable:`，含异常类型与目标 URL。
3. HTTP 非 2xx → reason 前缀 `platform_error:`，含 HTTP 状态码与目标 URL。
4. 检查侧异常（SDK 未装 / endpoint 配置缺失）→ reason 前缀 `checker_error:`。

另含分类优先级（checker > unreachable > platform）、异常路径不再被静默吞掉、
旧子类 `_do_health_check -> bool` 形态兼容等回归断言。
"""
import builtins
import sys
from unittest.mock import patch

import pytest

import requests
import httpx

# 可选平台 SDK：缺席只跳过本模块（沙箱健康检查用例全依赖它），不得让整轮收集
# 以 ImportError rc=2 中断——那会让门禁丢失其余全部用例结果（Issue #7578）。
pytest.importorskip("cubesandbox", reason="cubesandbox SDK 未安装：沙箱健康检查用例跳过")
from cubesandbox import ApiError  # noqa: E402

from src.domains.runtime.agents.sandbox.backends.cloud_base import (
    HEALTH_FAILURE_CHECKER,
    HEALTH_FAILURE_PLATFORM,
    HEALTH_FAILURE_UNREACHABLE,
    CloudProviderBase,
    health_failure_reason,
    health_from_probe_result,
    split_health_result,
)
from src.domains.runtime.agents.sandbox.backends.cubesandbox import (
    CubeSandboxAdapter,
    CubeSandboxProvider,
)
from src.domains.runtime.agents.sandbox.backends.devbox import (
    DevBoxAdapter,
    DevBoxProvider,
)

URL = "http://cube.example.com:3000"


def _cfg(**overrides):
    cfg = {"api_url": URL, "api_key": "test-key", "sandbox_domain": "cube.app"}
    cfg.update(overrides)
    return cfg


class TestPlatformReachable:
    """用例 1：平台可达。"""

    def test_adapter_healthy_true_and_reason_empty(self):
        with patch("cubesandbox.Sandbox.health", return_value={"status": "ok"}):
            healthy, reason = CubeSandboxAdapter().health_check(_cfg())
        assert healthy is True
        assert isinstance(healthy, bool)  # CLI/路由布尔语义不变
        assert reason == ""

    def test_provider_health_status_healthy(self):
        prov = CubeSandboxProvider(config=_cfg())
        with patch("cubesandbox.Sandbox.health", return_value={"status": "ok"}):
            status = prov.health()
        assert status.healthy is True
        assert status.reason == ""


class TestPlatformUnreachable:
    """用例 2：连接超时 / 连接被拒绝。"""

    def test_connection_refused(self):
        exc = requests.exceptions.ConnectionError(
            f"HTTPConnectionPool(host='cube.example.com', port=3000): "
            f"Max retries exceeded (Connection refused)")
        with patch("cubesandbox.Sandbox.health", side_effect=exc):
            healthy, reason = CubeSandboxAdapter().health_check(_cfg())
        assert healthy is False
        assert reason.startswith(f"{HEALTH_FAILURE_UNREACHABLE}: "), reason
        assert "ConnectionError" in reason
        assert URL in reason

    def test_connect_timeout(self):
        exc = requests.exceptions.ConnectTimeout("connection timed out")
        prov = CubeSandboxProvider(config=_cfg())
        with patch("cubesandbox.Sandbox.health", side_effect=exc):
            status = prov.health()
        assert status.healthy is False
        assert status.reason.startswith(f"{HEALTH_FAILURE_UNREACHABLE}: "), status.reason
        assert "ConnectTimeout" in status.reason
        assert URL in status.reason

    def test_dns_failure(self):
        import socket
        exc = socket.gaierror(-2, "Name or service not known")
        reason = health_failure_reason(exc, target_url=URL)
        assert reason.startswith(f"{HEALTH_FAILURE_UNREACHABLE}: "), reason
        assert "gaierror" in reason
        assert URL in reason


class TestPlatformHttpError:
    """用例 3：HTTP 非 2xx / 平台返回非 ok 状态。"""

    def test_sdk_http_status_error(self):
        exc = ApiError("upstream unavailable", 503)
        with patch("cubesandbox.Sandbox.health", side_effect=exc):
            healthy, reason = CubeSandboxAdapter().health_check(_cfg())
        assert healthy is False
        assert reason.startswith(f"{HEALTH_FAILURE_PLATFORM}: "), reason
        assert "HTTP 503" in reason
        assert "ApiError" in reason
        assert URL in reason

    def test_unauthorized_surfaces_status_code(self):
        exc = ApiError("bad api key", 401)
        reason = health_failure_reason(exc, target_url=URL)
        assert reason.startswith(f"{HEALTH_FAILURE_PLATFORM}: "), reason
        assert "HTTP 401" in reason

    def test_non_ok_probe_payload(self):
        with patch("cubesandbox.Sandbox.health",
                   return_value={"status": "error", "code": 502}):
            healthy, reason = CubeSandboxAdapter().health_check(_cfg())
        assert healthy is False
        assert reason.startswith(f"{HEALTH_FAILURE_PLATFORM}: "), reason
        assert "status=error" in reason
        assert "HTTP 502" in reason

    def test_legacy_truthy_payload_kept_true(self):
        """无 status 字段的返回沿用旧语义 bool(result)，不改变 healthy。"""
        with patch("cubesandbox.Sandbox.health", return_value={"ok": True}):
            healthy, reason = CubeSandboxAdapter().health_check(_cfg())
        assert healthy is True and reason == ""


DEVBOX_URL = "http://devbox.example.com:8080"


def _devbox_cfg(**overrides):
    cfg = {"api_url": DEVBOX_URL, "api_key": "test-key"}
    cfg.update(overrides)
    return cfg


class TestDevBoxHttpxFailures:
    """DevBox SDK 走 httpx：网络层异常必须归 `unreachable:` 而非检查侧异常。"""

    @pytest.mark.parametrize("exc", [
        httpx.ConnectError("connection refused"),
        httpx.ConnectTimeout("connect timed out"),
        httpx.ReadTimeout("read timed out"),
    ])
    def test_httpx_transport_errors_are_unreachable(self, exc):
        reason = health_failure_reason(exc, target_url=DEVBOX_URL)
        assert reason.startswith(f"{HEALTH_FAILURE_UNREACHABLE}: "), reason
        assert type(exc).__name__ in reason
        assert DEVBOX_URL in reason

    def test_devbox_provider_httpx_connect_error(self):
        exc = httpx.ConnectError("All connection attempts failed")
        with patch.object(DevBoxProvider, "_get_client", side_effect=exc):
            status = DevBoxProvider(config=_devbox_cfg()).health()
        assert status.healthy is False
        assert status.reason.startswith(f"{HEALTH_FAILURE_UNREACHABLE}: "), status.reason
        assert "ConnectError" in status.reason
        assert DEVBOX_URL in status.reason

    def test_devbox_adapter_httpx_read_timeout(self):
        exc = httpx.ReadTimeout("read timed out")
        with patch.object(DevBoxProvider, "_get_client", side_effect=exc):
            healthy, reason = DevBoxAdapter().health_check(_devbox_cfg())
        assert healthy is False
        assert reason.startswith(f"{HEALTH_FAILURE_UNREACHABLE}: "), reason
        assert "ReadTimeout" in reason
        assert DEVBOX_URL in reason

    def test_devbox_probe_thread_timeout(self):
        import time

        class _SlowSandboxes:
            def list(self, limit=1):  # noqa: ARG002 - SDK 签名对齐
                time.sleep(5)
                return []

        class _SlowClient:
            sandboxes = _SlowSandboxes()

        with patch.object(DevBoxProvider, "_get_client", return_value=_SlowClient()):
            status = DevBoxProvider(config=_devbox_cfg()).health()
        assert status.healthy is False
        assert status.reason.startswith(f"{HEALTH_FAILURE_UNREACHABLE}: Timeout"), status.reason
        assert DEVBOX_URL in status.reason
        assert "3s" in status.reason

    def test_httpx_status_error_keeps_platform_branch(self):
        req = httpx.Request("GET", DEVBOX_URL)
        resp = httpx.Response(503, request=req)
        exc = httpx.HTTPStatusError("server error", request=req, response=resp)
        reason = health_failure_reason(exc, target_url=DEVBOX_URL)
        assert reason.startswith(f"{HEALTH_FAILURE_PLATFORM}: "), reason
        assert "HTTP 503" in reason
        assert DEVBOX_URL in reason


class TestCheckerSideFailure:
    """用例 4：检查侧异常（SDK 未装 / 配置缺失）。"""

    def test_sdk_not_installed(self):
        prov = CubeSandboxProvider(config=_cfg())
        real_import = builtins.__import__

        def _fake_import(name, *args, **kwargs):
            if name == "cubesandbox" or name.startswith("cubesandbox."):
                raise ModuleNotFoundError(f"No module named '{name}'")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=_fake_import):
            status = prov.health()
        assert status.healthy is False
        assert status.reason.startswith(f"{HEALTH_FAILURE_CHECKER}: sdk_missing"), status.reason
        assert "ModuleNotFoundError" in status.reason
        assert URL in status.reason

    def test_missing_endpoint_provider(self):
        prov = CubeSandboxProvider(config={"api_key": "k"})
        status = prov.health()
        assert status.healthy is False
        assert status.reason.startswith(f"{HEALTH_FAILURE_CHECKER}: missing_config"), status.reason
        assert "api_url" in status.reason

    def test_missing_endpoint_adapter(self):
        healthy, reason = CubeSandboxAdapter().health_check({"api_key": "k", "api_url": ""})
        assert healthy is False
        assert reason.startswith(f"{HEALTH_FAILURE_CHECKER}: missing_config"), reason
        assert "platform=cubesandbox" in reason

    def test_missing_endpoint_devbox_adapter(self):
        healthy, reason = DevBoxAdapter().health_check({"api_key": "k"})
        assert healthy is False
        assert reason.startswith(f"{HEALTH_FAILURE_CHECKER}: missing_config"), reason
        assert "platform=devbox" in reason


class TestClassificationAndCompat:
    """分类优先级与既有契约兼容。"""

    def test_checker_beats_network_and_http(self):
        class _ConfigError(ValueError):
            status_code = 503

        reason = health_failure_reason(_ConfigError("endpoint 解析失败"), target_url=URL)
        assert reason.startswith(f"{HEALTH_FAILURE_CHECKER}: "), reason
        assert "HTTP 503" not in reason  # 优先级：检查侧配置错误 > 平台返回异常

    def test_network_beats_http_hint(self):
        class _TimeoutWithStatus(requests.exceptions.ConnectTimeout):
            status_code = 503

        exc = _TimeoutWithStatus("connection timed out")
        reason = health_failure_reason(exc, target_url=URL)
        assert reason.startswith(f"{HEALTH_FAILURE_UNREACHABLE}: "), reason
        assert "HTTP 503" not in reason  # 优先级：网络不可达 > 平台返回异常

    def test_split_health_result_compat(self):
        assert split_health_result(True) == (True, "")
        assert split_health_result(False) == (False, "")
        assert split_health_result((True, "ignored")) == (True, "ignored")
        assert split_health_result((False, f"{HEALTH_FAILURE_UNREACHABLE}: x")) == (
            False, f"{HEALTH_FAILURE_UNREACHABLE}: x")

    def test_legacy_bool_subclass_gets_reason(self):
        class _Legacy(CloudProviderBase):
            provider_name = "legacy"

            def _do_health_check(self):  # 旧形态：只返回 bool
                return False

        status = _Legacy().health()
        assert status.healthy is False
        assert status.reason.startswith(f"{HEALTH_FAILURE_CHECKER}: "), status.reason
        assert "without exception detail" in status.reason

    def test_health_from_probe_result_bool_true(self):
        assert health_from_probe_result(True) == (True, "")

    def test_exception_path_not_silently_swallowed(self):
        """异常路径必须写入 reason（不再出现 healthy=false + reason 空）。"""
        prov = CubeSandboxProvider(config=_cfg())
        with patch("cubesandbox.Sandbox.health", side_effect=RuntimeError("boom")):
            status = prov.health()
        assert status.healthy is False
        assert status.reason.strip(), "health=false 时 reason 不得为空"
        assert "RuntimeError" in status.reason

class TestRequestsConfigErrorsAreNotNetworkFailure:
    """复审 CS3-04：requests 的配置类异常不是「平台不可达」。

    缺 schema／URL 非法／缺 URL 属配置错误（platform_error 一侧），若被并进
    `unreachable:`，排障会被引向「网络不通」的错误方向。
    """

    @pytest.mark.parametrize("exc", [
        requests.exceptions.MissingSchema("Invalid URL 'cube.example.com': No scheme supplied"),
        requests.exceptions.InvalidSchema("No connection adapters were found for 'ftp://cube.example.com'"),
        requests.exceptions.URLRequired("URL is required"),
    ])
    def test_config_errors_are_not_unreachable(self, exc):
        reason = health_failure_reason(exc, target_url=URL)
        assert not reason.startswith(f"{HEALTH_FAILURE_UNREACHABLE}: "), reason
        # 归「检查侧」（请求构造失败），既不是网络不可达、也不是平台 HTTP 错误。
        assert reason.startswith(f"{HEALTH_FAILURE_CHECKER}: "), reason
        assert type(exc).__name__ in reason

    def test_real_connection_error_still_unreachable(self):
        exc = requests.exceptions.ConnectionError("connection refused")
        reason = health_failure_reason(exc, target_url=URL)
        assert reason.startswith(f"{HEALTH_FAILURE_UNREACHABLE}: "), reason

class TestHttpStatusTextExtraction:
    """复审 F4：文案兜底只认带 HTTP 前缀的状态码，裸三位数（如 500ms）不得当真。"""

    def test_bare_number_in_message_is_not_an_http_status(self):
        exc = RuntimeError("request timed out after 500ms")
        reason = health_failure_reason(exc, target_url=URL)
        assert "HTTP 500" not in reason, reason

    def test_http_prefixed_code_is_still_recognized(self):
        exc = RuntimeError("HTTP 503 from upstream probe endpoint")
        reason = health_failure_reason(exc, target_url=URL)
        assert reason.startswith(f"{HEALTH_FAILURE_PLATFORM}: "), reason
        assert "HTTP 503" in reason, reason

    def test_status_code_attribute_still_wins(self):
        class _Exc(RuntimeError):
            status_code = 502

        reason = health_failure_reason(_Exc("bad gateway"), target_url=URL)
        assert "HTTP 502" in reason, reason
