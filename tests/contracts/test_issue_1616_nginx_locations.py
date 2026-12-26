import os

_REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")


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
