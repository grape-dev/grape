"""`/_internal/info` 已整体下线（2026-12-15 裁定）的钉面。

历史背景：管理台曾硬编码控制面地址 38083，之后改造为「进程自报」——数据面开
`/_internal/info` 端点，mgmt 环回直连取回 bind/control_url/node 展示。再之后用户
裁定连「数据面进程」展示块一起下线（跨机部署下环回探不到、面板价值归零），端点
与探测链路随之删除——数据面在哪、绑什么口，看部署 env 与 nginx conf。

本文件钉住删除后的边界：
- 数据面进程只保留公开 /healthz（只回存活事实，无任何拓扑）；
- deploy 模板保留 nginx 404 挡板（防将来任何东西占这个路径）；
- 管理台路由不再有探测调用与 dataplane_live 字段。
"""
from __future__ import annotations

import pathlib
import re

from src.domains.mgmt.routes import llm_broker_admin as adm

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_dataplane_has_no_internal_info_endpoint():
    """数据面进程不提供 /_internal/info——自报拓扑的通道已删除。"""
    src = (ROOT / "scripts/grape-broker-run.py").read_text(encoding="utf-8")
    assert "_internal" not in src, "数据面进程不得再出现 _internal 端点"
    # healthz 只回存活事实
    pub = src[src.index('@app.get("/healthz")'):src.index('return app')]
    assert 'return {"ok": True, "name": "llm-proxy"}' in pub


def test_public_healthz_leaks_no_topology():
    """公开 /healthz 无 bind/control/node/端口 env（保留原钉面）。"""
    src = (ROOT / "scripts/grape-broker-run.py").read_text(encoding="utf-8")
    pub = src[src.index('@app.get("/healthz")'):src.index('return app')]
    for key in ("bind", "control_url", "node", "GRAPE_LLM_BROKER_PORT"):
        assert key not in pub, f"公开 healthz 泄漏了 {key}"


def test_admin_route_has_no_live_probe():
    """管理台路由无探测调用、无 dataplane_live/defaults 响应字段。"""
    src = (ROOT / "src/domains/mgmt/routes/llm_broker_admin.py").read_text(encoding="utf-8")
    for token in ("_probe_dataplane_live", "_resolve_probe_addr",
                  "dataplane_live", "dataplane_defaults", "dataplane_probe"):
        assert token not in src, f"管理台路由残留 {token}"


def test_edge_still_blocks_internal_path():
    """nginx 仍显式 404 /llm-gw/_internal——端点删了，边缘挡板保留。"""
    conf = (ROOT / "deploy/nginx-grape-four-process.conf").read_text(encoding="utf-8")
    assert re.search(r"location\s+~\s+\^/llm-gw/_internal\s*\{\s*return\s+404;\s*\}", conf), \
        "对外入口未屏蔽 /llm-gw/_internal"


# ===== probe URL 拼接：origin + 当前前缀（2026-12-15，origin 化回归修复）=====

def test_probe_url_is_origin_plus_current_prefix(monkeypatch):
    """探测必须打 <origin+当前前缀>/healthz——只拼 origin 会探到主控自己的
    healthz，恒 200 假阳性（数据面死了也绿）。"""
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

    # 切前缀 → 探测跟随
    monkeypatch.setattr(
        "src.domains.runtime.llm_broker_settings.get_settings",
        lambda force=False: {**cur, "mode": "external", "dataplane_path": "/llm-gw-r"})
    out = adm.probe_llm_broker(body=None, user={})
    assert hit["url"] == "http://127.0.0.1:8090/llm-gw-r/healthz", hit["url"]


# ===== 草稿探测：先验通再保存（2026-12-15）=====

class _P:
    broker_url = None
    dataplane_path = None


def test_probe_accepts_draft_before_save(monkeypatch):
    """带草稿 body 时按草稿拼 URL 探测——未保存的新配置先验通再保存。"""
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

    # 草稿 origin + 草稿前缀 → 探草稿拼的入口
    d = _P(); d.broker_url = "http://127.0.0.1:8090"; d.dataplane_path = "/llm-gw-r"
    out = adm.probe_llm_broker(body=d, user={})
    assert hit["url"] == "http://127.0.0.1:8090/llm-gw-r/healthz", hit["url"]
    assert out["ok"] is True

    # 草稿只改前缀 → origin 用已保存值
    d2 = _P(); d2.dataplane_path = "/llm-gw-x"
    adm.probe_llm_broker(body=d2, user={})
    assert hit["url"] == "http://saved.example.com/llm-gw-x/healthz", hit["url"]

    # 无 body → 已保存配置（旧行为不变）
    adm.probe_llm_broker(body=None, user={})
    assert hit["url"] == "http://saved.example.com/llm-gw/healthz", hit["url"]

    # 非法前缀草稿 → 显式拒绝不探测
    d3 = _P(); d3.broker_url = "http://x"; d3.dataplane_path = "no-slash"
    out = adm.probe_llm_broker(body=d3, user={})
    assert out["ok"] is False and "invalid dataplane_path" in out["reason"]


def test_probe_rejects_nginx_fallback_html(monkeypatch):
    """前缀未铺 nginx location 时请求落 SPA 兜底（登录页 HTML + 200）——
    只认数据面契约体 {"ok": true}，HTML 200 判 fail（实测 /llm-gw-py 假绿）。"""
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

    # 真 healthz 契约体
    class _Resp2(_Resp):
        text = '{"ok": true}'

        def json(self):
            return {"ok": True, "name": "llm-proxy"}

    monkeypatch.setattr("httpx.get", lambda url, timeout=None: _Resp2())
    out = adm.probe_llm_broker(body=None, user={})
    assert out["ok"] is True and out["reason"] == ""


def test_probe_rejects_ok_true_without_llm_proxy_name(monkeypatch):
    """前缀误指到其它同样回 {"ok":true} 的服务（含主控自己的 healthz）——
    name 不是 llm-proxy 必须判 fail，否则恒 200 假阳性。"""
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
    """表单清空 origin 点探测：显式空串草稿必须拦——与保存口径一致。

    曾回落已保存 origin 静默探通旧配置，「不填也能探通」造成能保存的
    假象（保存时空串会被必填校验拦——探测与保存口径必须一致）。
    """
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
    # None（没带字段）→ 回落已保存（老行为兼容）
    out = adm.probe_llm_broker(body=None, user={})
    assert out["ok"] is True and out["url"] == "http://saved.example.com/llm-gw/healthz"


def test_all_gateway_confs_carry_broker_blocks():
    """钉面：五份网关配置（deploy/ 四份 + Docker 编排实际挂载的一份）必须
    齐备 broker 两块——控制面 /api/runtime/llm-broker/ 404 挡板（凭据
    oracle 只许环回）与数据面 /api/llm-proxy/ 转发（SSE 禁缓冲 + 空闲
    语义超时）。Docker 拓扑漏配曾让数据面 404 + 控制面裸暴露（同为一次
    实锤），逐份点名防「补了四份漏第五份」复发。"""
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
        # external 形态入口：缺 /llm-gw/ 块时 external 票（/llm-gw/api/llm-proxy/t1/...）
        # 在该拓扑静默 404——失败可见化由本块保证（无第五进程时 502 而非 404）
        assert "location /llm-gw/ {" in text, \
            f"{rel} 缺 external 数据面网关入口（/llm-gw/ 前缀剥离块）"
        assert "location ~ ^/llm-gw/_internal { return 404; }" in text, \
            f"{rel} 缺 /llm-gw/_internal 挡板"
        assert "location ~ ^/llm-gw/metrics$ { return 404; }" in text, \
            f"{rel} 缺 /llm-gw/metrics 挡板"
        # 上游可解析校验：静态主机名的 proxy_pass 必须命中本文件 upstream 块
        # （nginx 启动期解析 DNS，未定义上游=网关容器重启循环）；变量形式豁免
        # 但其所在 location 必须带 resolver（请求期解析，缺服务时 502 可见失败
        # 而非启动失败——跨 location 的 resolver 不算数）
        import re as _re
        ups = set(_re.findall(r"^\s*upstream\s+(\S+)\s*\{", text, _re.M))
        # 带路径的静态 proxy_pass（http://host[:port]/path）同样启动期解析主机名
        for host in _re.findall(r"proxy_pass\s+http://([A-Za-z_][\w.-]*)(?::\d+)?(?:/[\w./-]*)?;\s*\n", text):
            if host in ("127.0.0.1", "localhost") or _re.match(r"^\d+\.\d+\.\d+\.\d+$", host):
                continue
            assert host in ups, \
                f"{rel} proxy_pass 指向未定义上游 {host}（nginx 启动即失败）"
        for m in _re.finditer(r"proxy_pass\s+(\$\w+)\s*;", text):
            # 变量 proxy_pass 所在 location 块内必须有自己的 resolver
            seg = text[text.rfind("location", 0, m.start()):]
            seg = seg[: seg.index("}") + 1]
            assert "resolver " in seg, \
                f"{rel} 变量形式 proxy_pass 缺 location 内 resolver（无法请求期解析）"
