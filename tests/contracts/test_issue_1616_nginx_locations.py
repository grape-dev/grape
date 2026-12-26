import os

import pytest

_REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")

_FOUR_PROCESS_CONFS = (
    "deploy/nginx-grape-cluster.conf",
    "deploy/nginx-grape-compose.conf",
    "deploy/nginx-grape-four-process.conf",
)


def _conf() -> str:
    with open(os.path.join(_REPO_ROOT, "deploy/nginx-grape.conf"), encoding="utf-8") as f:
        return f.read()


def test_openapi_json_has_dedicated_location():
    conf = _conf()
    assert "location = /openapi.json" in conf
    assert "proxy_pass http://127.0.0.1:38080;" in conf.split("location = /openapi.json", 1)[1].split("}", 1)[0]


def test_static_openapi_json_has_dedicated_location():
    conf = _conf()
    assert "location /static/" in conf
    block = conf.split("location /static/", 1)[1].split("}", 1)[0]
    assert "proxy_pass http://127.0.0.1:38080;" in block


def test_dedicated_locations_precede_catch_all():
    conf = _conf()
    i_static = conf.index("location /static/")
    i_openapi = conf.index("location = /openapi.json")
    i_catch_all = conf.index("location / {")
    assert i_static < i_catch_all and i_openapi < i_catch_all


def test_contract_locations_are_no_cache():
    conf = _conf()
    block_static = conf.split("location /static/", 1)[1].split("}", 1)[0]
    block_openapi = conf.split("location = /openapi.json", 1)[1].split("}", 1)[0]
    assert "no-cache" in block_static
    assert "no-cache" in block_openapi


# Issue #7649：a2a base sha resolve 只读入口必须有到 worker 的独立分流，且不与
# /api/a2a、/api/a2a/status 的 event 分流冲突（更长前缀优先匹配）。


@pytest.mark.parametrize("conf_path", _FOUR_PROCESS_CONFS)
def test_a2a_base_sha_location_routes_to_worker(conf_path):
    with open(os.path.join(_REPO_ROOT, conf_path), encoding="utf-8") as f:
        conf = f.read()
    assert "location /api/a2a/base-sha/" in conf
    block = conf.split("location /api/a2a/base-sha/", 1)[1].split("}", 1)[0]
    assert "grape_worker" in block
    # /api/a2a 本身仍走 event，不受新分流影响。
    a2a_block = conf.split("location /api/a2a {", 1)[1].split("}", 1)[0]
    assert "grape_event" in a2a_block
    # location 一旦出现 proxy_set_header 即不再继承 server 级头部，须与相邻 /api/a2a
    # 一样显式透传真实客户端 IP/协议。
    if conf_path in ("deploy/nginx-grape-compose.conf",
                     "deploy/nginx-grape-four-process.conf"):
        for header in ("X-Real-IP", "X-Forwarded-For", "X-Forwarded-Proto"):
            assert header in block, (conf_path, header)
            assert header in a2a_block, (conf_path, header)


@pytest.mark.parametrize("conf_path", _FOUR_PROCESS_CONFS)
def test_a2a_base_sha_prefix_is_longer_than_a2a(conf_path):
    with open(os.path.join(_REPO_ROOT, conf_path), encoding="utf-8") as f:
        conf = f.read()
    # 更长前缀保证 base-sha 请求不会落进 /api/a2a → event（否则 405）。
    assert conf.index("location /api/a2a/base-sha/") < conf.index("location /api/a2a {")
