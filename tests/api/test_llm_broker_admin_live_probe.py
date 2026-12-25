from __future__ import annotations

import pathlib
import re

from src.domains.mgmt.routes import llm_broker_admin as adm

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_dataplane_has_no_internal_info_endpoint():
    src = (ROOT / "scripts/grape-broker-run.py").read_text(encoding="utf-8")
    assert "_internal" not in src, "数据面进程不得再出现 _internal 端点"
    pub = src[src.index('@app.get("/healthz")'):src.index('return app')]
    assert 'return {"ok": True, "name": "llm-proxy"}' in pub


def test_public_healthz_leaks_no_topology():
    src = (ROOT / "scripts/grape-broker-run.py").read_text(encoding="utf-8")
    pub = src[src.index('@app.get("/healthz")'):src.index('return app')]
    for key in ("bind", "control_url", "node", "GRAPE_LLM_BROKER_PORT"):
        assert key not in pub, f"公开 healthz 泄漏了 {key}"


def test_admin_route_has_no_live_probe():
    src = (ROOT / "src/domains/mgmt/routes/llm_broker_admin.py").read_text(encoding="utf-8")
    for token in ("_probe_dataplane_live", "_resolve_probe_addr",
                  "dataplane_live", "dataplane_defaults", "dataplane_probe"):
        assert token not in src, f"管理台路由残留 {token}"


def test_edge_still_blocks_internal_path():
    conf = (ROOT / "deploy/nginx-grape-four-process.conf").read_text(encoding="utf-8")
    assert re.search(r"location\s+~\s+\^/llm-gw/_internal\s*\{\s*return\s+404;\s*\}", conf), \
        "对外入口未屏蔽 /llm-gw/_internal"



def test_probe_url_is_origin_plus_current_prefix(monkeypatch):
    hit = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"ok": True, "name": "llm-proxy"}

    def _get(url, timeout=None):
        hit["url"] = url
        return _Resp()

    monkeypatch.setattr("httpx.get", _get)
    cur = {"broker_url": "http://127.0.0.1:8090", "dataplane_path": ""}
    monkeypatch.setattr(
        "src.domains.runtime.llm_broker_settings.get_settings",
        lambda force=False: {**cur, "mode": "external"})
    import importlib
    out = adm.probe_llm_broker(body=None, user={})
    assert hit["url"] == "http://127.0.0.1:8090/llm-gw/healthz", hit["url"]
    assert out["ok"] is True

    monkeypatch.setattr(
        "src.domains.runtime.llm_broker_settings.get_settings",
        lambda force=False: {**cur, "mode": "external", "dataplane_path": "/llm-gw-r"})
    out = adm.probe_llm_broker(body=None, user={})
    assert hit["url"] == "http://127.0.0.1:8090/llm-gw-r/healthz", hit["url"]



class _P:
    broker_url = None
    dataplane_path = None


def test_probe_accepts_draft_before_save(monkeypatch):
    hit = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"ok": True, "name": "llm-proxy"}

    monkeypatch.setattr("httpx.get", lambda url, timeout=None: (hit.__setitem__("url", url) or _Resp()))
    cur = {"broker_url": "http://saved.example.com", "dataplane_path": ""}
    monkeypatch.setattr(
        "src.domains.runtime.llm_broker_settings.get_settings",
        lambda force=False: {**cur, "mode": "external"})

    d = _P(); d.broker_url = "http://127.0.0.1:8090"; d.dataplane_path = "/llm-gw-r"
    out = adm.probe_llm_broker(body=d, user={})
    assert hit["url"] == "http://127.0.0.1:8090/llm-gw-r/healthz", hit["url"]
    assert out["ok"] is True

    d2 = _P(); d2.dataplane_path = "/llm-gw-x"
    adm.probe_llm_broker(body=d2, user={})
    assert hit["url"] == "http://saved.example.com/llm-gw-x/healthz", hit["url"]

    adm.probe_llm_broker(body=None, user={})
    assert hit["url"] == "http://saved.example.com/llm-gw/healthz", hit["url"]

    d3 = _P(); d3.broker_url = "http://x"; d3.dataplane_path = "no-slash"
    out = adm.probe_llm_broker(body=d3, user={})
    assert out["ok"] is False and "invalid dataplane_path" in out["reason"]


def test_probe_rejects_nginx_fallback_html(monkeypatch):
    class _Resp:
        status_code = 200
        text = "<!DOCTYPE html><html>...login page...</html>"

        def json(self):
            raise ValueError("not json")

    monkeypatch.setattr("httpx.get", lambda url, timeout=None: _Resp())
    cur = {"broker_url": "http://saved.example.com", "dataplane_path": "/llm-gw-py"}
    monkeypatch.setattr(
        "src.domains.runtime.llm_broker_settings.get_settings",
        lambda force=False: {**cur, "mode": "external"})
    out = adm.probe_llm_broker(body=None, user={})
    assert out["ok"] is False, "HTML 兜底页被当成探测通过"
    assert "non-JSON" in out["reason"]

    class _Resp2(_Resp):
        text = '{"ok": true}'

        def json(self):
            return {"ok": True, "name": "llm-proxy"}

    monkeypatch.setattr("httpx.get", lambda url, timeout=None: _Resp2())
    out = adm.probe_llm_broker(body=None, user={})
    assert out["ok"] is True and out["reason"] == ""


def test_probe_rejects_ok_true_without_llm_proxy_name(monkeypatch):
    class _Resp:
        status_code = 200
        text = '{"ok": true}'

        def json(self):
            return {"ok": True}

    monkeypatch.setattr("httpx.get", lambda url, timeout=None: _Resp())
    cur = {"broker_url": "http://saved.example.com", "dataplane_path": "/llm-gw"}
    monkeypatch.setattr(
        "src.domains.runtime.llm_broker_settings.get_settings",
        lambda force=False: {**cur, "mode": "external"})
    out = adm.probe_llm_broker(body=None, user={})
    assert out["ok"] is False, "其它服务的 ok:true 被当成 llm-proxy 探测通过"
    assert "llm-proxy healthz contract" in out["reason"]


def test_probe_rejects_explicitly_empty_origin_draft(monkeypatch):
    class _Resp:
        status_code = 200

        def json(self):
            return {"ok": True, "name": "llm-proxy"}

    monkeypatch.setattr("httpx.get", lambda url, timeout=None: _Resp())
    monkeypatch.setattr(
        "src.domains.runtime.llm_broker_settings.get_settings",
        lambda force=False: {"broker_url": "http://saved.example.com",
                             "dataplane_path": "", "mode": "external"})
    d = _P(); d.broker_url = ""; d.dataplane_path = "/llm-gw"
    out = adm.probe_llm_broker(body=d, user={})
    assert out["ok"] is False and "empty" in out["reason"], out
    out = adm.probe_llm_broker(body=None, user={})
    assert out["ok"] is True and out["url"] == "http://saved.example.com/llm-gw/healthz"


def test_all_gateway_confs_carry_broker_blocks():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    confs = [
        "deploy/nginx-grape.conf",
        "deploy/nginx-grape-four-process.conf",
        "deploy/nginx-grape-cluster.conf",
        "deploy/nginx-grape-compose.conf",
        "docker/nginx-site.conf",
    ]
    for rel in confs:
        text = (root / rel).read_text(encoding="utf-8")
        assert "location /api/runtime/llm-broker/ {" in text, \
            f"{rel} 缺控制面 404 挡板（/resolve 凭据 oracle 不得经公网网关）"
        assert "location /api/llm-proxy/ {" in text, \
            f"{rel} 缺数据面转发块（embedded 沙箱流量在该拓扑会 404）"
        seg = text[text.index("location /api/llm-proxy/ {"):]
        seg = seg[:seg.index("}")]
        assert "proxy_buffering off" in seg and "600s" in seg, \
            f"{rel} 数据面块缺 SSE 流控（禁缓冲 + 空闲语义超时）"
        assert "location /llm-gw/ {" in text, \
            f"{rel} 缺 external 数据面网关入口（/llm-gw/ 前缀剥离块）"
        assert "location ~ ^/llm-gw/_internal { return 404; }" in text, \
            f"{rel} 缺 /llm-gw/_internal 挡板"
        assert "location ~ ^/llm-gw/metrics$ { return 404; }" in text, \
            f"{rel} 缺 /llm-gw/metrics 挡板"
        import re as _re
        ups = set(_re.findall(r"^\s*upstream\s+(\S+)\s*\{", text, _re.M))
        for host in _re.findall(r"proxy_pass\s+http://([A-Za-z_][\w.-]*)(?::\d+)?(?:/[\w./-]*)?;\s*\n", text):
            if host in ("127.0.0.1", "localhost") or _re.match(r"^\d+\.\d+\.\d+\.\d+$", host):
                continue
            assert host in ups, \
                f"{rel} proxy_pass 指向未定义上游 {host}（nginx 启动即失败）"
        for m in _re.finditer(r"proxy_pass\s+(\$\w+)\s*;", text):
            seg = text[text.rfind("location", 0, m.start()):]
            seg = seg[: seg.index("}") + 1]
            assert "resolver " in seg, \
                f"{rel} 变量形式 proxy_pass 缺 location 内 resolver（无法请求期解析）"
