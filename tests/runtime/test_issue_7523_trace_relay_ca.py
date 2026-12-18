"""Issue #7523：worker relay TLS CA 显式解析，不继承宿主机注入的本机 venv 路径。

覆盖：
- 环境 CA 指向不存在路径 → 降级运行机 certifi/系统 CA，并告警含路径与来源变量名；
- 环境 CA 路径有效 → 采用该路径；
- relay POST 显式传 verify（非 True/None），从根本屏蔽 requests 的环境变量合并；
- 证书正常时一批 span 导出返回 SUCCESS（不回归既有导出语义）；
- 启动自检只记录 ca_bundle 诊断字段，不改变 ok / enforce 结果、不 fail-fast。
"""

import logging
import os

import pytest

_LOG = "devops-bot"


@pytest.fixture(autouse=True)
def _clear_ca_warnings():
    from src.kernel import otel

    otel._ca_warned.clear()
    yield
    otel._ca_warned.clear()


@pytest.fixture(autouse=True)
def _isolate_ca_env(monkeypatch):
    for var in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE"):
        monkeypatch.delenv(var, raising=False)


def _certifi_path() -> str:
    import certifi

    return certifi.where()


def test_invalid_env_ca_falls_back_to_certifi_and_warns(monkeypatch, caplog, tmp_path):
    from src.kernel import otel

    missing = str(tmp_path / "absent" / "cacert.pem")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", missing)

    with caplog.at_level(logging.WARNING, logger=_LOG):
        info = otel.resolve_ca_bundle()

    assert info["exists"] is True
    assert info["fallback"] is True
    assert info["source_var"] == "certifi"
    assert info["verify"] == _certifi_path()
    assert info["verify"] != missing

    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(missing in m and "REQUESTS_CA_BUNDLE" in m for m in msgs), msgs


def test_valid_env_ca_path_is_used(monkeypatch, tmp_path):
    from src.kernel import otel

    ca = tmp_path / "ca.pem"
    ca.write_text("dummy")
    monkeypatch.setenv("CURL_CA_BUNDLE", str(ca))

    info = otel.resolve_ca_bundle()

    assert info["verify"] == str(ca)
    assert info["source_var"] == "CURL_CA_BUNDLE"
    assert info["exists"] is True
    assert info["fallback"] is False


def test_invalid_env_is_skipped_when_later_candidate_valid(monkeypatch, caplog, tmp_path):
    from src.kernel import otel

    missing = str(tmp_path / "absent.pem")
    valid = tmp_path / "ca.pem"
    valid.write_text("dummy")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", missing)
    monkeypatch.setenv("CURL_CA_BUNDLE", str(valid))

    with caplog.at_level(logging.WARNING, logger=_LOG):
        info = otel.resolve_ca_bundle()

    assert info["verify"] == str(valid)
    assert info["source_var"] == "CURL_CA_BUNDLE"
    assert info["fallback"] is False
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(missing in m and "REQUESTS_CA_BUNDLE" in m for m in msgs), msgs


def test_relay_post_passes_explicit_verify(monkeypatch, tmp_path):
    from src.kernel import otel
    import requests

    missing = str(tmp_path / "absent.pem")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", missing)
    captured = {}

    def _fake_post(url, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(requests, "post", _fake_post)

    otel._default_relay_post("https://master.test/api/runtime/traces", b"x", {}, 5)

    # 显式路径（非 True/None）时 requests 不再合并环境变量，本机路径无法劫持校验。
    assert captured["verify"] == _certifi_path()
    assert captured["verify"] != missing
    assert captured["verify"] is not True


def test_export_success_with_normal_cert():
    """证书正常（注入 post seam 返回 2xx）→ 一批 span 导出 SUCCESS，语义不回归。"""
    from src.kernel import otel
    from opentelemetry.sdk.trace.export import SpanExportResult

    class _Resp:
        status_code = 200
        text = "ok"

    def _post(url, payload, headers, timeout):
        return _Resp()

    exp = otel._RelaySpanExporter(
        "https://master.test/api/runtime/traces", post=_post, sleep=lambda s: None)

    from opentelemetry.sdk.trace import TracerProvider

    span = TracerProvider().get_tracer("issue-7523-test").start_span("unit")
    span.end()

    assert exp.export([span]) == SpanExportResult.SUCCESS


def test_assembly_selfcheck_ca_bundle_is_diagnostic_only(monkeypatch, tmp_path):
    """新增 ca_bundle 字段只记录：ok 与 enforce 结果不变、缺失证书不 fail-fast。"""
    from src.kernel import assembly_selfcheck as sc
    import src.kernel.ports._base as base

    monkeypatch.setattr(base, "bound_names",
                        lambda: ["vcs_cards", "vcs_provider", "pipeline"])
    missing = str(tmp_path / "absent.pem")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", missing)

    report = sc.check_assembly(role="test")

    assert report["ok"] is True
    assert sc.enforce(report, log=None, fail_fast=False) is True
    diag = report["ca_bundle"]
    assert set(diag) == {"path", "source_var", "exists", "fallback"}
    assert diag["exists"] is True
    assert diag["fallback"] is True
    assert diag["source_var"] == "certifi"


def test_assembly_selfcheck_missing_ca_does_not_fail_fast(monkeypatch, tmp_path):
    """certifi 不可用（系统 CA 兜底）时自检仍不改 ok、不 fail-fast。"""
    from src.kernel import assembly_selfcheck as sc
    import src.kernel.ports._base as base
    import sys

    monkeypatch.setattr(base, "bound_names",
                        lambda: ["vcs_cards", "vcs_provider", "pipeline"])
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(tmp_path / "absent.pem"))
    # 让惰性 import certifi 失败 → 退回 verify=True / system，且不报错。
    monkeypatch.setitem(sys.modules, "certifi", None)

    report = sc.check_assembly(role="test")

    assert report["ok"] is True
    assert sc.enforce(report, log=None, fail_fast=False) is True
    assert report["ca_bundle"]["source_var"] == "system"
    assert report["ca_bundle"]["exists"] is False


def test_kernel_top_level_has_no_requests_or_certifi():
    """kernel import 期只依赖标准库：otel 顶层不得出现 requests/certifi import。"""
    import ast

    from src.kernel import otel as otel_module

    tree = ast.parse(open(otel_module.__file__, encoding="utf-8").read())
    top_level = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level.add(node.module.split(".")[0])
    assert "requests" not in top_level
    assert "certifi" not in top_level
    assert os.path.isfile(_certifi_path())