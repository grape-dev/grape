"""Insight 进程承载的前缀，必须都有指向 insight upstream 的 location。

这是一条**按进程归属**校验的契约，不是按路径清单手抄的：前缀从
``src/api/grape_insight_server.py`` 里 ``app.include_router(...)`` 反推，
新增一个 insight 侧 router 却忘了加 nginx location 时，这里会直接红。

历史坑（本轮实测）：``/api/track/`` 只挂在 insight 进程，三份分裂配置都没给它
location，于是请求落到兜底 ``location /`` → mgmt。mgmt 上这个路径命中的是
GET-only 的 SPA 兜底路由，表现为:

    POST /api/track/collect  -> 405  allow: GET, HEAD      （裸报文，非平台信封）
    GET  /api/track/collect  -> 404
    GET  /api/track/health   -> 404

405 声称允许 GET、GET 又回 404，两个状态码互相矛盾；直接连 insight 容器却是
``400 bad_batch``（处理器到达）。埋点全链路在私有化多进程部署下静默失效。
"""
import ast
import os
import re

import pytest

_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
_INSIGHT_APP = os.path.join(_ROOT, "src/api/grape_insight_server.py")
_ROUTES_DIR = "src/domains/insight/routes"
_TRACK_ROUTES = "src/domains/insight/track/routes.py"

# 分裂部署的三份配置 → 各自的 insight upstream 名（cluster 用的是 grape_insight）
_CONFS = {
    "deploy/nginx-grape-cluster.conf": "grape_insight",
    "deploy/nginx-grape-compose.conf": "grape_insight_server",
    "deploy/nginx-grape-four-process.conf": "grape_insight_server",
}


def _read(rel: str) -> str:
    with open(os.path.join(_ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _router_prefix(rel: str) -> str:
    """取模块里 ``APIRouter(prefix=...)`` 的字面量前缀；无前缀返回空串。"""
    tree = ast.parse(_read(rel), filename=rel)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not (isinstance(fn, ast.Name) and fn.id == "APIRouter"):
            continue
        for kw in node.keywords:
            if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                return str(kw.value.value)
        return ""
    raise AssertionError(f"{rel} 里找不到 APIRouter(...)")


def _insight_prefixes() -> dict:
    """insight 进程实际挂载的 router 前缀 → 来源文件。

    无前缀的 router（``health.py``，只提供 ``/api/health``）跳过：该路径在
    mgmt 上同名可用，加独立 location 反而会把 /api/health 拆走。
    """
    src = _read("src/api/grape_insight_server.py")
    tree = ast.parse(src, filename=_INSIGHT_APP)

    # 模块别名 → 文件。insight.routes 是多名字 import，track 是 `import x as y`。
    alias_file = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "src.domains.insight.routes":
                for a in node.names:
                    alias_file[a.asname or a.name] = f"{_ROUTES_DIR}/{a.name}.py"
            elif node.module == "src.domains.insight":
                for a in node.names:
                    if a.name == "track":
                        alias_file[a.asname or a.name] = _TRACK_ROUTES

    mounted = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not (isinstance(fn, ast.Attribute) and fn.attr == "include_router"):
            continue
        if not node.args:
            continue
        arg = node.args[0]
        # app.include_router(<mod>.router)
        if isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name):
            mod = arg.value.id
            if mod in alias_file:
                mounted.append(alias_file[mod])

    assert mounted, "没能从 grape_insight_server.py 解析出任何 include_router"

    out = {}
    for rel in mounted:
        p = _router_prefix(rel)
        if p:
            out[p] = rel
    return out


def _location_block(conf: str, prefix: str):
    """返回匹配 ``location <prefix>[/]`` 的块文本；没有则 None。"""
    m = re.search(r"location\s+" + re.escape(prefix) + r"/?\s*\{", conf)
    if not m:
        return None
    i = conf.index("{", m.start())
    depth = 0
    for k in range(i, len(conf)):
        if conf[k] == "{":
            depth += 1
        elif conf[k] == "}":
            depth -= 1
            if depth == 0:
                return conf[m.start():k + 1]
    raise AssertionError(f"unbalanced location block for {prefix}")


def test_insight_app_mounts_track_and_metrics_routers():
    """先钉住反推结果本身，避免解析器悄悄空转成"全部通过"。"""
    prefixes = _insight_prefixes()
    for expect in ("/api/track", "/api/obs", "/api/dashboard", "/api/search", "/api/latency"):
        assert expect in prefixes, f"未从 insight 进程解析出 {expect}，解析器可能失效：{prefixes}"


@pytest.mark.parametrize("conf_rel", sorted(_CONFS))
def test_every_insight_prefix_has_a_location(conf_rel):
    conf = _read(conf_rel)
    missing = [p for p in _insight_prefixes() if _location_block(conf, p) is None]
    assert not missing, (
        f"{conf_rel} 缺少这些 insight 前缀的 location: {missing}。"
        "它们会落到兜底 location / → mgmt，在 mgmt 上不存在该路由，"
        "POST 被 SPA 兜底路由拦成 405（allow: GET, HEAD）、GET 回 404。"
    )


@pytest.mark.parametrize("conf_rel", sorted(_CONFS))
def test_insight_prefixes_point_at_the_insight_upstream(conf_rel):
    conf = _read(conf_rel)
    upstream = _CONFS[conf_rel]
    wrong = {}
    for p in _insight_prefixes():
        block = _location_block(conf, p)
        if block is None:
            continue  # 由上面那条用例负责报缺失
        if f"proxy_pass http://{upstream}" not in block:
            wrong[p] = block.splitlines()[1].strip() if "\n" in block else block
    assert not wrong, f"{conf_rel} 里这些前缀没指向 {upstream}: {wrong}"


def test_track_location_matches_with_trailing_slash():
    """/api/track/ 必须带尾斜杠，否则 /api/trackback 之类的路径也会被吞进来。"""
    for conf_rel in _CONFS:
        conf = _read(conf_rel)
        assert re.search(r"location\s+/api/track/\s*\{", conf), (
            f"{conf_rel}: location 应写成 `location /api/track/`（带尾斜杠）"
        )
